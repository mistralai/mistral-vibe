from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
import json
from pathlib import Path
import sys
import time

import pytest
import watchfiles
from watchfiles._rust_notify import WatchfilesRustInternalError

from vibe.app_server import _pull_request_cache as cache_module
from vibe.app_server._pull_request_cache import (
    CachedPullRequest,
    PullRequestCache,
    Read,
    ReadFailure,
    close_pull_request_cache,
    read_recently,
)
from vibe.core.git.forge_sync import (
    ForgeSyncError,
    GitHubPullRequestRef,
    GitHubQuota,
    PullRequestActivity,
    PullRequestFingerprint,
    PullRequestSnapshot,
    RateLimitedSyncError,
)
from vibe.core.session.artifacts import (
    GitHubPullRequestDetails,
    GitLabMergeRequestDetails,
)


def _details(number: int) -> GitHubPullRequestDetails:
    return GitHubPullRequestDetails(
        repo_host="github.com",
        repo_owner="mistralai",
        repo_name="vibe",
        pull_request_number=number,
        state="open",
        source_branch="",
        target_branch="",
        author="",
        provider_created_at=None,
        provider_updated_at=None,
        provider_closed_at=None,
        provider_merged_at=None,
        merge_commit_sha=None,
    )


def _key(number: int) -> str:
    return f"github.com/mistralai/vibe/pull/{number}"


def _snapshot(
    state: str = "open", source_repository: str | None = "mistralai/vibe"
) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        state=state,  # type: ignore[arg-type]
        title="Fix login",
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        source_repository=source_repository,
    )


class _GitHub:
    """GitHub as the cache's batch readers see it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fingerprints: dict[int, str] = {}
        self.activity: dict[int, str] = {}
        self.states: dict[int, str] = {}
        self.missing: set[int] = set()
        self.without_head_repository: set[int] = set()
        self.check_batches: list[list[int]] = []
        self.full_batches: list[list[int]] = []
        self.subscribed_reads: list[list[int]] = []
        self.quota: GitHubQuota | None = None
        self.error: Exception | None = None
        monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
        monkeypatch.setattr(cache_module, "read_github_checks", self.checks)
        monkeypatch.setattr(cache_module, "read_github_pull_requests", self.full)

    def checks(
        self,
        gh_path,
        host,
        refs: list[GitHubPullRequestRef],
        subscribed: frozenset[GitHubPullRequestRef] = frozenset(),
    ):
        if self.error is not None:
            raise self.error
        self.check_batches.append([ref.number for ref in refs])
        return (
            {
                ref: None
                if ref.number in self.missing
                else PullRequestFingerprint(
                    self.fingerprints.get(ref.number, "a"),
                    self.activity.get(ref.number, "x") if ref in subscribed else None,
                )
                for ref in refs
            },
            self.quota,
        )

    def full(
        self,
        gh_path,
        host,
        refs: list[GitHubPullRequestRef],
        checked_at,
        subscribed: frozenset[GitHubPullRequestRef] = frozenset(),
    ):
        self.full_batches.append([ref.number for ref in refs])
        self.subscribed_reads.append(sorted(ref.number for ref in subscribed))
        return (
            {
                ref: replace(
                    _snapshot(
                        self.states.get(ref.number, "open"),
                        None
                        if ref.number in self.without_head_repository
                        else "mistralai/vibe",
                    ),
                    activity=PullRequestActivity(head_sha="abc")
                    if ref in subscribed
                    else None,
                )
                for ref in refs
            },
            self.quota,
        )


async def _pass(cache: PullRequestCache) -> None:
    await cache._pass()


def _manual(cache: PullRequestCache) -> PullRequestCache:
    """A cache whose refresh passes the test runs itself (``_pass``)."""
    cache._ensure_running = lambda: None  # type: ignore[method-assign]
    return cache


class _Owner:
    """An owner of watches that records the reads it is told of."""

    def __init__(self, cache: PullRequestCache, *, attached: bool = False) -> None:
        self.reads: list[Read] = []
        self.cache = cache
        cache.own(self, self.reads.append, attached=attached)

    def watch(self, session_id: str, *numbers: int) -> None:
        self.cache.watch(self, session_id, [(_key(n), _details(n)) for n in numbers])

    def states(self) -> list[tuple[str, bool]]:
        return [
            (
                read.entry.error_type
                if isinstance(read.entry, ReadFailure)
                else read.entry.snapshot.state,
                read.changed,
            )
            for read in self.reads
        ]


@pytest.fixture
def cache(tmp_path: Path) -> PullRequestCache:
    return _manual(PullRequestCache(tmp_path / "pull-requests"))


@pytest.mark.asyncio
async def test_one_check_query_covers_every_watched_pull_request(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    owner = _Owner(cache)
    owner.watch("s1", 1, 2)
    owner.watch("s2", 2, 3)

    await _pass(cache)

    # One query for the three PRs, the shared one included once.
    assert [sorted(batch) for batch in github.check_batches] == [[1, 2, 3]]
    assert sorted(n for batch in github.full_batches for n in batch) == [1, 2, 3]
    entry = cache.get(_key(2))
    assert entry is not None
    assert entry.snapshot.source_branch == "fix/login"


@pytest.mark.asyncio
async def test_an_unchanged_fingerprint_skips_the_full_read(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    _Owner(cache).watch("s1", 1, 2)
    await _pass(cache)
    github.full_batches.clear()
    # The next refresh is due.
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)
    github.fingerprints[2] = "b"

    await _pass(cache)

    assert github.full_batches == [[2]]


@pytest.mark.asyncio
async def test_a_pull_request_whose_fork_is_gone_is_not_read_in_full_again(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    github.without_head_repository.add(1)
    _Owner(cache).watch("s1", 1, 2)
    await _pass(cache)
    github.full_batches.clear()
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)

    await _pass(cache)

    assert github.full_batches == []


@pytest.mark.asyncio
async def test_a_fresh_entry_written_without_the_head_repository_is_read_in_full_once(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    github = _GitHub(monkeypatch)
    cache_module._write_entry(
        tmp_path / "pull-requests",
        CachedPullRequest(
            external_key=_key(1),
            snapshot=_snapshot(source_repository=None),
            read_at=cache_module._now_iso(),
            full_read_at=cache_module._now_iso(),
            fingerprint="a",
        ),
    )
    _Owner(cache).watch("s1", 1)

    await _pass(cache)
    await _pass(cache)

    assert github.full_batches == [[1]]


@pytest.mark.asyncio
async def test_a_fresh_gitlab_entry_is_not_read_again_by_a_background_pass(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key = "gitlab.com/mistralai/vibe/-/merge_requests/1"
    fetched: list[GitLabMergeRequestDetails] = []
    monkeypatch.setattr(
        cache_module,
        "fetch_gitlab_merge_request",
        lambda details, read_at: fetched.append(details) or _snapshot(),
    )
    cache_module._write_entry(
        tmp_path / "pull-requests",
        CachedPullRequest(
            external_key=key,
            snapshot=_snapshot(source_repository=None),
            read_at=cache_module._now_iso(),
            full_read_at=cache_module._now_iso(),
        ),
    )
    owner = _Owner(cache)
    cache.watch(
        owner,
        "s1",
        [
            (
                key,
                GitLabMergeRequestDetails(
                    repo_host="gitlab.com",
                    project_path="mistralai/vibe",
                    merge_request_iid=1,
                    state="open",
                    source_branch="",
                    target_branch="",
                    author="",
                    provider_created_at=None,
                    provider_updated_at=None,
                    provider_closed_at=None,
                    provider_merged_at=None,
                    merge_commit_sha=None,
                ),
            )
        ],
    )

    await _pass(cache)

    assert fetched == []


@pytest.mark.asyncio
async def test_an_older_process_rewriting_an_entry_keeps_its_head_repository(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    github = _GitHub(monkeypatch)
    _Owner(cache).watch("s1", 1)
    await _pass(cache)
    github.full_batches.clear()
    read = cache.get(_key(1))
    assert read is not None
    cache_module._write_entry(
        tmp_path / "pull-requests",
        read.model_copy(
            update={
                "snapshot": replace(read.snapshot, source_repository=None),
                "head_repository_read": False,
                "read_at": cache_module._now_iso(),
            }
        ),
    )
    await cache._read_changed({cache_module._entry_file(tmp_path, _key(1)).name})
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)

    await _pass(cache)

    entry = cache.get(_key(1))
    assert entry is not None
    assert entry.snapshot.source_repository == "mistralai/vibe"
    assert github.full_batches == []


@pytest.mark.asyncio
async def test_a_pull_request_github_no_longer_returns_is_not_read_in_full(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    owner = _Owner(cache)
    owner.watch("s1", 1)
    await _pass(cache)
    github.full_batches.clear()
    owner.reads.clear()
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)
    github.missing.add(1)

    await _pass(cache)
    await _pass(cache)

    assert github.full_batches == []
    assert owner.states() == [("NotFound", False), ("NotFound", False)]
    entry = cache.get(_key(1))
    assert entry is not None
    assert entry.snapshot.state == "open"


@pytest.mark.asyncio
async def test_a_client_refresh_checks_first_and_a_turn_end_reads_in_full(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    _Owner(cache).watch("s1", 1)
    await _pass(cache)
    github.check_batches.clear()
    github.full_batches.clear()

    # Fresh, and nothing changed: a client asking costs one check.
    cache.refresh([_key(1)], full=False)
    await _pass(cache)
    assert (github.check_batches, github.full_batches) == ([[1]], [])

    # A turn end may change what the check does not see.
    cache.refresh([_key(1)], full=True)
    await _pass(cache)
    assert github.full_batches == [[1]]


@pytest.mark.asyncio
async def test_a_fresh_read_by_another_process_is_not_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    first = _manual(PullRequestCache(tmp_path / "pull-requests"))
    second = _manual(PullRequestCache(tmp_path / "pull-requests"))
    _Owner(first).watch("s1", 1)
    _Owner(second).watch("s2", 1)

    await _pass(first)
    await _pass(second)

    assert github.check_batches == [[1]]


@pytest.mark.asyncio
async def test_a_pull_request_another_process_is_reading_is_left_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    directory = tmp_path / "pull-requests"
    cache = _manual(PullRequestCache(directory))
    _Owner(cache).watch("s1", 1)
    directory.mkdir(parents=True, exist_ok=True)
    cache_module._claim(directory, _key(1), cache_module.time.time())

    await _pass(cache)

    assert github.check_batches == []


@pytest.mark.asyncio
async def test_an_asked_for_read_waits_for_another_process_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The other process may only check; a turn end wants a full read.
    github = _GitHub(monkeypatch)
    monkeypatch.setattr(cache_module, "_CLAIM_RETRY_SECONDS", 0.0)
    directory = tmp_path / "pull-requests"
    cache = _manual(PullRequestCache(directory))
    _Owner(cache).watch("s1", 1)
    directory.mkdir(parents=True, exist_ok=True)
    cache_module._claim(directory, _key(1), cache_module.time.time())

    cache.refresh([_key(1)], full=True)
    await _pass(cache)
    assert github.full_batches == []

    cache_module._release_claim(directory, _key(1))
    await asyncio.sleep(0)
    await _pass(cache)
    assert github.full_batches == [[1]]


def test_an_unwatched_pull_request_reads_its_last_read_from_disk(
    tmp_path: Path,
) -> None:
    # Listing a peer session's PRs must not show the status at creation
    # when another process read them.
    directory = tmp_path / "pull-requests"
    now = cache_module._now_iso()
    cache_module._write_entry(
        directory,
        CachedPullRequest(
            external_key=_key(1),
            snapshot=_snapshot("merged"),
            read_at=now,
            full_read_at=now,
        ),
    )

    entry = PullRequestCache(directory).get(_key(1))

    assert entry is not None
    assert entry.snapshot.state == "merged"


@pytest.mark.asyncio
async def test_merged_pull_requests_are_settled_and_closed_ones_read_at_turn_end(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    github.states = {1: "merged", 2: "closed"}
    _Owner(cache).watch("s1", 1, 2)
    await _pass(cache)
    github.check_batches.clear()
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)

    await _pass(cache)
    cache.refresh([_key(1), _key(2)], full=False)
    await _pass(cache)
    assert github.check_batches == []

    # A turn end may have reopened the closed one.
    cache.refresh([_key(1), _key(2)], full=True)
    await _pass(cache)
    assert github.full_batches[-1] == [2]


@pytest.mark.asyncio
async def test_a_rate_limit_pauses_the_host_until_its_reset(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    github.error = RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0)
    _Owner(cache).watch("s1", 1)

    await _pass(cache)
    github.error = None
    cache.refresh([_key(1)], full=True)
    await _pass(cache)

    assert github.check_batches == []
    assert github.full_batches == []


@pytest.mark.asyncio
async def test_a_full_read_asked_for_during_a_rate_limit_runs_after_it(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    _Owner(cache).watch("s1", 1)
    await _pass(cache)
    github.full_batches.clear()

    # A turn end asks for a full read; the pass meets a rate limit.
    github.error = RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0)
    cache.refresh([_key(1)], full=True)
    await _pass(cache)
    github.error = None
    await _pass(cache)
    assert github.full_batches == []

    for host in cache._hosts.values():
        host.paused_until = 0.0
    await _pass(cache)

    assert github.full_batches == [[1]]


@pytest.mark.asyncio
async def test_a_failed_check_does_not_stop_an_asked_for_full_read(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    owner = _Owner(cache)
    owner.watch("s1", 1, 2)
    await _pass(cache)
    github.full_batches.clear()
    owner.reads.clear()
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)

    github.error = ForgeSyncError("gh api graphql timed out")
    cache.refresh([_key(1)], full=True)
    await _pass(cache)

    assert github.full_batches == [[1]]
    assert sorted(owner.states()) == [("ForgeSyncError", False), ("open", False)]


@pytest.mark.asyncio
async def test_background_reads_keep_the_quota_reserve(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    github.quota = GitHubQuota(remaining=400, limit=5000, reset_at=4_102_444_800.0)
    _Owner(cache).watch("s1", 1)
    await _pass(cache)
    github.check_batches.clear()
    github.full_batches.clear()
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)

    await _pass(cache)
    assert github.check_batches == []

    # The user asked: the reserve is for that.
    cache.refresh([_key(1)], full=False)
    await _pass(cache)
    assert github.check_batches == [[1]]


@pytest.mark.asyncio
async def test_owners_learn_which_reads_changed_the_status(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    owner = _Owner(cache)
    owner.watch("s1", 1)
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)

    await _pass(cache)
    github.fingerprints[1] = "b"
    await _pass(cache)
    # A failed read keeps the status; the owner learns of it.
    github.error = ForgeSyncError("gh failed")
    await _pass(cache)
    github.error = None
    github.states[1] = "merged"
    github.fingerprints[1] = "c"
    await _pass(cache)

    assert owner.states() == [
        ("open", True),
        ("open", False),
        ("ForgeSyncError", False),
        ("merged", True),
    ]
    assert all(read.local for read in owner.reads)


@pytest.mark.asyncio
async def test_each_owner_hears_its_sessions_once(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Desktop's sidebar subscription and an attached session watch the same
    # session: the attached session announces it, the subscription does not.
    _GitHub(monkeypatch)
    attached = _Owner(cache, attached=True)
    sidebar = _Owner(cache)
    attached.watch("s1", 1)
    sidebar.watch("s1", 1)
    sidebar.watch("s2", 2)

    await _pass(cache)

    assert [read.session_id for read in attached.reads] == ["s1"]
    assert [read.session_id for read in sidebar.reads] == ["s2"]

    # The session closes: the sidebar still shows it and keeps it fresh.
    cache.release(attached)
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)
    sidebar.reads.clear()
    await _pass(cache)
    assert sorted(read.session_id for read in sidebar.reads) == ["s1", "s2"]

    # The sidebar goes away: nothing is watched, nothing is read.
    cache.release(sidebar)
    github_after = _GitHub(monkeypatch)
    await _pass(cache)
    assert github_after.check_batches == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failed_starts", [0, 1], ids=["watch starts", "watch fails to start once"]
)
async def test_a_read_by_another_process_reaches_the_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_starts: int
) -> None:
    directory = tmp_path / "pull-requests"
    real_awatch = watchfiles.awatch

    # Linux inotify limit reached: the watcher cannot be created.
    async def awatch(*args, **kwargs):
        nonlocal failed_starts
        if failed_starts:
            failed_starts -= 1
            raise WatchfilesRustInternalError(
                "Error creating recommended watcher: Too many open files (os error 24)"
            )
        async for changes in real_awatch(*args, **kwargs):
            yield changes

    monkeypatch.setattr(watchfiles, "awatch", awatch)
    monkeypatch.setattr(cache_module, "_WATCH_RETRY_INITIAL_SECONDS", 0.0)

    def write(state: str) -> None:
        now = cache_module._now_iso()
        cache_module._write_entry(
            directory,
            CachedPullRequest(
                external_key=_key(1),
                snapshot=_snapshot(state),
                read_at=now,
                full_read_at=now,
                head_repository_read=True,
            ),
        )

    # Fresh: this process's refresher does not read GitHub itself.
    write("open")
    github = _GitHub(monkeypatch)
    cache = PullRequestCache(directory)
    reads: asyncio.Queue[Read] = asyncio.Queue()
    cache.own("sidebar", reads.put_nowait, attached=False)
    cache.watch("sidebar", "s1", [(_key(1), _details(1))])

    # Write until the file watch, which starts in the background, sees it.
    async def delivered() -> Read:
        while True:
            write("merged")
            with suppress(TimeoutError):
                return await asyncio.wait_for(reads.get(), timeout=0.5)

    read = await asyncio.wait_for(delivered(), timeout=10)
    assert isinstance(read.entry, CachedPullRequest)
    assert read.entry.snapshot.state == "merged"
    assert not read.local
    assert github.check_batches == []
    await cache.aclose()


@pytest.mark.asyncio
async def test_a_subscribed_pull_request_is_read_with_its_activity(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    _Owner(cache).watch("s1", 1, 2)
    cache.set_subscribed([_key(1)])

    await _pass(cache)

    assert github.subscribed_reads == [[], [1]]
    subscribed = cache.get(_key(1))
    assert subscribed is not None
    assert subscribed.snapshot.activity == PullRequestActivity(head_sha="abc")
    assert subscribed.activity_fingerprint == "x"
    other = cache.get(_key(2))
    assert other is not None
    assert other.snapshot.activity is None


@pytest.mark.asyncio
async def test_a_subscribed_pull_request_is_read_again_when_its_activity_changes(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    owner = _Owner(cache)
    owner.watch("s1", 1)
    cache.set_subscribed([_key(1)])
    await _pass(cache)
    github.full_batches.clear()
    owner.reads.clear()
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)

    await _pass(cache)
    assert github.full_batches == []

    github.activity[1] = "y"
    await _pass(cache)

    assert github.full_batches == [[1]]
    # A comment is not a change of status.
    assert owner.states() == [("open", False), ("open", False)]


@pytest.mark.asyncio
async def test_a_newly_subscribed_pull_request_is_read_in_full_once(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    _Owner(cache).watch("s1", 1)
    await _pass(cache)
    github.full_batches.clear()
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)

    cache.set_subscribed([_key(1)])
    await _pass(cache)
    await _pass(cache)

    assert github.full_batches == [[1]]


@pytest.mark.asyncio
async def test_a_newly_subscribed_pull_request_is_read_before_its_status_goes_stale(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    _Owner(cache).watch("s1", 1)
    await _pass(cache)
    github.full_batches.clear()

    cache.set_subscribed([_key(1)])
    await _pass(cache)

    assert github.full_batches == [[1]]
    subscribed = cache.get(_key(1))
    assert subscribed is not None
    assert subscribed.snapshot.activity == PullRequestActivity(head_sha="abc")


@pytest.mark.asyncio
async def test_subscribed_pull_requests_are_read_in_smaller_batches(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _GitHub(monkeypatch)
    numbers = range(1, 9)
    _Owner(cache).watch("s1", *numbers)
    cache.set_subscribed(_key(n) for n in numbers)

    await _pass(cache)

    assert [len(batch) for batch in github.full_batches] == [3, 3, 2]


def test_an_entry_written_before_subscriptions_still_loads(tmp_path: Path) -> None:
    directory = tmp_path / "pull-requests"
    directory.mkdir()
    now = cache_module._now_iso()
    legacy = {
        "external_key": _key(1),
        "snapshot": {
            "state": "open",
            "title": "Fix login",
            "source_branch": "fix/login",
            "target_branch": "main",
            "author": "pierre",
        },
        "read_at": now,
        "full_read_at": now,
        "fingerprint": "a",
    }
    cache_module._entry_file(directory, _key(1)).write_text(json.dumps(legacy))

    entry = PullRequestCache(directory).get(_key(1))

    assert entry is not None
    assert entry.snapshot.activity is None
    assert entry.activity_fingerprint is None


@pytest.mark.asyncio
async def test_watching_no_pull_requests_starts_no_background_tasks(
    tmp_path: Path,
) -> None:
    cache = PullRequestCache(tmp_path / "pull-requests")
    owner = _Owner(cache, attached=True)

    owner.watch("s1")
    assert cache._task is None
    assert cache._watch_task is None

    owner.watch("s1", 1)
    assert cache._task is not None
    assert cache._watch_task is not None

    cache.unwatch(owner, "s1")
    await asyncio.sleep(0)
    assert cache._task is None
    assert cache._watch_task is None
    await cache.aclose()


@pytest.mark.asyncio
async def test_an_unchanged_check_does_not_undo_a_read_taken_while_it_ran(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    github = _GitHub(monkeypatch)
    _Owner(cache).watch("s1", 1)
    await _pass(cache)
    monkeypatch.setattr(cache_module, "REFRESH_SECONDS", 0.0)
    check_started = threading.Event()
    release_check = threading.Event()
    answer_check = github.checks

    def slow_checks(*args, **kwargs):
        if not check_started.is_set():
            check_started.set()
            release_check.wait(timeout=5)
        return answer_check(*args, **kwargs)

    monkeypatch.setattr(cache_module, "read_github_checks", slow_checks)

    background = asyncio.create_task(_pass(cache))
    await asyncio.to_thread(check_started.wait, 5)
    github.states[1] = "merged"
    await cache.read_now(_key(1), _details(1))
    release_check.set()
    await background

    entry = cache.get(_key(1))
    assert entry is not None
    assert entry.snapshot.state == "merged"


@pytest.mark.asyncio
async def test_each_client_reads_its_pull_requests_with_its_own_environment(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two clients of a shared server with different GitHub tokens,
      each watching its own PR.
    *Do*: Run a refresh pass, from no client's context.
    *Assert*: Each PR is read with the token of the client that watches it.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        session_environ,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    tokens: dict[int, str | None] = {}
    checks = github.checks

    def checks_as(gh_path, host, refs, subscribed=frozenset()):
        for ref in refs:
            tokens[ref.number] = session_environ().get("GH_TOKEN")
        return checks(gh_path, host, refs, subscribed)

    monkeypatch.setattr(cache_module, "read_github_checks", checks_as)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "a"})):
        client_a = _Owner(cache)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "b"})):
        client_b = _Owner(cache)
    client_a.watch("s1", 1)
    client_b.watch("s2", 2)

    # Do
    await _pass(cache)

    # Assert
    assert tokens == {1: "a", 2: "b"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing_tokens", "expected_tokens", "expected_a", "expected_b"),
    [
        ({}, ["a"], [("open", True)], [("open", True)]),
        ({"a"}, ["a", "b"], [("open", True)], [("open", True)]),
        (
            {"a", "b"},
            ["a", "b"],
            [("ForgeSyncError", False)],
            [("ForgeSyncError", False)],
        ),
    ],
    ids=["read once", "read again when it fails", "each hears its failure"],
)
async def test_a_pull_request_two_clients_watch_is_read_once(
    cache: PullRequestCache,
    monkeypatch: pytest.MonkeyPatch,
    failing_tokens: set[str],
    expected_tokens: list[str],
    expected_a: list[tuple[str, bool]],
    expected_b: list[tuple[str, bool]],
) -> None:
    """*Prepare*: Two clients with different GitHub tokens watch the same PR;
      some tokens fail to read it.
    *Do*: Run a refresh pass.
    *Assert*: The PR is read with the next client's token only when a read
      fails; each client hears one read: the successful one, else its own
      failure.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        session_environ,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    tokens: list[str | None] = []
    checks = github.checks

    def checks_as(gh_path, host, refs, subscribed=frozenset()):
        token = session_environ().get("GH_TOKEN")
        tokens.append(token)
        if token in failing_tokens:
            raise ForgeSyncError("gh failed")
        return checks(gh_path, host, refs, subscribed)

    monkeypatch.setattr(cache_module, "read_github_checks", checks_as)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "a"})):
        client_a = _Owner(cache)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "b"})):
        client_b = _Owner(cache)
    client_a.watch("s1", 1)
    client_b.watch("s2", 1)

    # Do
    await _pass(cache)

    # Assert
    assert tokens == expected_tokens
    assert client_a.states() == expected_a
    assert client_b.states() == expected_b


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variable", "expected"),
    [
        ("HTTPS_PROXY", {1: "a", 2: "b"}),
        ("GH_REPO", {1: "a", 2: "b"}),
        ("GITHUB_API_URL", {1: "a", 2: "b"}),
        ("APPDATA", {1: "a", 2: "b"}),
        ("OAUTH_TOKEN", {1: "a", 2: "b"}),
        ("CI_JOB_TOKEN", {1: "a", 2: "b"}),
        ("TERM_SESSION_ID", {1: "a", 2: "a"}),
    ],
)
async def test_clients_share_an_environment_only_when_their_forge_variables_agree(
    cache: PullRequestCache,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    expected: dict[int, str],
) -> None:
    """*Prepare*: Two clients that differ in one variable, each watching its
      own PR.
    *Do*: Run a refresh pass.
    *Assert*: A variable ``gh`` or ``glab`` reads (a proxy, a ``GH_*``/
      ``GITHUB_*`` name, a config folder, glab's token fallbacks) has each PR read in its own client's environment; any
      other variable lets one environment read both.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        session_environ,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    reads: dict[int, str | None] = {}
    checks = github.checks

    def checks_as(gh_path, host, refs, subscribed=frozenset()):
        for ref in refs:
            reads[ref.number] = session_environ().get(variable)
        return checks(gh_path, host, refs, subscribed)

    monkeypatch.setattr(cache_module, "read_github_checks", checks_as)
    with using_session_environment(SessionEnvironment.from_client({variable: "a"})):
        client_a = _Owner(cache)
    with using_session_environment(SessionEnvironment.from_client({variable: "b"})):
        client_b = _Owner(cache)
    client_a.watch("s1", 1)
    client_b.watch("s2", 2)

    # Do
    await _pass(cache)

    # Assert
    assert reads == expected


@pytest.mark.asyncio
async def test_the_refresh_task_does_not_inherit_the_client_that_starts_it(
    tmp_path: Path,
) -> None:
    """*Prepare*: A client's environment in effect.
    *Do*: Start the cache's refresh tasks from it, as its first watch does.
    *Assert*: The tasks run without that environment.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        current_session_environment,
        using_session_environment,
    )

    # Prepare
    cache = PullRequestCache(tmp_path / "pull-requests")
    seen: list[object] = []

    async def run() -> None:
        seen.append(current_session_environment())

    cache._run = run  # type: ignore[method-assign]
    cache._watch_files = run  # type: ignore[method-assign]

    # Do
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "a"})):
        cache._ensure_running()
    tasks = [task for task in (cache._task, cache._watch_task) if task is not None]
    await asyncio.gather(*tasks)

    # Assert
    assert seen == [None, None]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executables")
@pytest.mark.parametrize(
    ("owners", "expected"),
    [
        (["desktop"], ["no-key"]),
        (["cli"], ["has-key"]),
        (["desktop", "cli"], ["no-key", "has-key"]),
    ],
    ids=["desktop", "cli", "desktop and cli share no read"],
)
async def test_a_desktop_clients_pull_requests_are_read_without_the_mistral_key(
    cache: PullRequestCache,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    owners: list[str],
    expected: list[str],
) -> None:
    """*Prepare*: The shell exports a ``MISTRAL_API_KEY``; a Desktop client
      (no ambient key, as its connection's policy says) and a CLI client
      watch the same PR, with the same environment; ``gh`` records whether
      it got the key, then fails.
    *Do*: Run a refresh pass, from no client's context.
    *Assert*: The Desktop client's ``gh`` gets no key and the CLI's gets it;
      the two never share a read, and each hears the failure once.
    """
    from vibe.utils.api_keys import connection_api_key_policy

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "cli-key")
    log = tmp_path / "gh.log"
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'if [ -n "$MISTRAL_API_KEY" ]; then echo has-key; else echo no-key; fi'
        f' >> "{log}"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: str(gh))
    policies = {
        "desktop": connection_api_key_policy(
            allow_cli_oidc=False, allow_ambient_mistral_api_key=False
        ),
        "cli": connection_api_key_policy(),
    }
    watching: list[_Owner] = []
    for owner in owners:
        with policies[owner]:
            watching.append(_Owner(cache))
        watching[-1].watch(owner, 1)

    # Do
    await _pass(cache)

    # Assert
    assert log.read_text(encoding="utf-8").split() == expected
    assert [owner.states() for owner in watching] == [
        [("ForgeSyncError", False)] for _ in owners
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executables")
@pytest.mark.parametrize(
    ("owner", "expected"), [("desktop", "no-key"), ("cli", "has-key")]
)
async def test_what_a_desktop_clients_listener_starts_gets_no_mistral_key(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch, owner: str, expected: str
) -> None:
    """*Prepare*: The shell exports a ``MISTRAL_API_KEY``; a Desktop client
      (no ambient key) or a CLI client watches a PR, and its listener starts
      a task that runs a child on each read, as an auto-merge default does.
    *Do*: Run a refresh pass, from no client's context, as the poller does.
    *Assert*: The child gets the key only for the CLI client.
    """
    import contextvars
    import subprocess

    from vibe.utils.api_keys import connection_api_key_policy
    from vibe.utils.session_environment import session_environ

    # Prepare
    _GitHub(monkeypatch)
    monkeypatch.setenv("MISTRAL_API_KEY", "cli-key")
    started: list[asyncio.Task[str]] = []

    def child() -> str:
        return subprocess.run(
            [
                "/bin/sh",
                "-c",
                'if [ -n "$MISTRAL_API_KEY" ]; then echo has-key; else echo no-key; fi',
            ],
            env=dict(session_environ()),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def listener(read: Read) -> None:
        started.append(asyncio.create_task(asyncio.to_thread(child)))

    policy = (
        connection_api_key_policy(
            allow_cli_oidc=False, allow_ambient_mistral_api_key=False
        )
        if owner == "desktop"
        else connection_api_key_policy()
    )
    with policy:
        cache.own(listener, listener, attached=True)
    cache.watch(listener, "s1", [(_key(1), _details(1))])

    # Do
    await asyncio.create_task(_pass(cache), context=contextvars.Context())

    # Assert
    assert [await task for task in started] == [expected]


@pytest.mark.asyncio
async def test_a_failed_read_now_reaches_the_owners_of_its_account_whatever_policy(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A Desktop client registered a watch; its session reads a
      PR now from a request under another policy (a CLI connection driving
      it), with the same environment, and the read fails.
    *Do*: Read the PR now.
    *Assert*: The owner hears the failure: it read as the same account.
    """
    from vibe.utils.api_keys import connection_api_key_policy

    # Prepare
    _GitHub(monkeypatch)

    def failing(*args: object, **kwargs: object) -> None:
        raise ForgeSyncError("gh failed")

    monkeypatch.setattr(cache_module, "read_github_pull_requests", failing)
    with connection_api_key_policy(
        allow_cli_oidc=False, allow_ambient_mistral_api_key=False
    ):
        desktop = _Owner(cache, attached=True)
    desktop.watch("s1", 1)

    # Do
    with connection_api_key_policy():
        read = await cache.read_now(_key(1), _details(1))

    # Assert
    assert read is None
    assert desktop.states() == [("ForgeSyncError", False)]


@pytest.mark.asyncio
async def test_a_rate_limit_on_one_clients_token_pauses_only_its_reads(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two clients with different GitHub tokens on the same host;
      client A's token is rate limited.
    *Do*: Run a pass, then ask for every PR again and run another.
    *Assert*: The second pass reads B's PR with B's token, and A's PR not at
      all until its reset; a PR both watch is read with B's token.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        session_environ,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    reads: list[tuple[str | None, list[int]]] = []
    checks = github.checks

    def checks_as(gh_path, host, refs, subscribed=frozenset()):
        token = session_environ().get("GH_TOKEN")
        reads.append((token, sorted(ref.number for ref in refs)))
        if token == "a":
            raise RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0)
        return checks(gh_path, host, refs, subscribed)

    monkeypatch.setattr(cache_module, "read_github_checks", checks_as)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "a"})):
        client_a = _Owner(cache)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "b"})):
        client_b = _Owner(cache)
    client_a.watch("s1", 1, 3)
    client_b.watch("s2", 2, 3)
    await _pass(cache)
    reads.clear()

    # Do
    cache.refresh([_key(1), _key(2), _key(3)], full=True)
    await _pass(cache)

    # Assert
    assert reads == [("b", [2, 3])]
    assert cache._due == {_key(1): "full"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variables_a", "variables_b", "b_paused"),
    [
        (
            {"GH_TOKEN": "t", "PATH": "/a/bin"},
            {"GH_TOKEN": "t", "PATH": "/b/bin", "HTTPS_PROXY": "http://proxy"},
            True,
        ),
        ({"HOME": "/home/u"}, {"HOME": "/home/u", "PATH": "/b/bin"}, True),
        ({"GH_TOKEN": "t"}, {"GH_TOKEN": "u"}, False),
        ({"GH_TOKEN": "t"}, {"GH_TOKEN": "t", "GH_CONFIG_DIR": "/b/gh"}, False),
        ({"HOME": "/home/u"}, {"HOME": "/home/v"}, False),
        ({"GH_TOKEN": "t"}, {"GH_TOKEN": "t", "GITLAB_TOKEN": "u"}, True),
    ],
    ids=[
        "same token, another PATH and proxy",
        "same home, another PATH",
        "another token",
        "another gh config folder",
        "another home",
        "same gh token, another gitlab token",
    ],
)
async def test_a_rate_limit_pauses_every_client_of_the_same_account(
    cache: PullRequestCache,
    monkeypatch: pytest.MonkeyPatch,
    variables_a: dict[str, str],
    variables_b: dict[str, str],
    b_paused: bool,
) -> None:
    """*Prepare*: Two clients watch their own PR on one host; their
      environments differ.
    *Do*: Run a pass where client A's read hits the rate limit, then ask for
      both PRs again and run another.
    *Assert*: B is paused, and its PR never read, exactly when it reads as
      the same GitHub account (same token, or same config folder):
      ``PATH``, the proxies and GitLab's token do not change it.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        session_environ,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    reads: list[tuple[str, list[int]]] = []
    checks = github.checks
    client_a_env = SessionEnvironment.from_client(variables_a)
    client_b_env = SessionEnvironment.from_client(variables_b)

    def checks_as(gh_path, host, refs, subscribed=frozenset()):
        client = "a" if dict(session_environ()) == dict(client_a_env.vars) else "b"
        reads.append((client, sorted(ref.number for ref in refs)))
        if client == "a":
            raise RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0)
        return checks(gh_path, host, refs, subscribed)

    monkeypatch.setattr(cache_module, "read_github_checks", checks_as)
    with using_session_environment(client_a_env):
        _Owner(cache).watch("s1", 1)
    with using_session_environment(client_b_env):
        _Owner(cache).watch("s2", 2)

    # Do
    await _pass(cache)
    cache.refresh([_key(1), _key(2)], full=True)
    await _pass(cache)

    # Assert
    with using_session_environment(client_b_env):
        assert cache.paused(_details(2)) is b_paused
    assert reads == [("a", [1])] + ([] if b_paused else [("b", [2]), ("b", [2])])


def test_an_account_key_holds_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """*Prepare*: A client environment with GitHub and GitLab tokens.
    *Do*: Key its account.
    *Assert*: The key names no token and no variable, and the same tokens
      key another account in another process (another key secret).
    """
    from vibe.utils.session_environment import SessionEnvironment

    # Prepare
    environment = SessionEnvironment.from_client({
        "GH_TOKEN": "ghp_secret_value_123",
        "GITLAB_TOKEN": "glpat-secret-value-456",
        "HOME": "/home/u",
    })

    # Do
    keys = [
        cache_module._account_key(host, environment)
        for host in ("github:github.com", "gitlab:gitlab.com")
    ]
    monkeypatch.setattr(cache_module, "_ACCOUNT_KEY_SECRET", b"another process")
    elsewhere = cache_module._account_key("github:github.com", environment)

    # Assert
    for key in keys:
        for secret in ("ghp_secret_value_123", "glpat-secret-value-456", "GH_"):
            assert secret not in key
        assert len(key) == 64
    assert elsewhere != keys[0]


def test_an_account_key_reads_only_its_forges_variables() -> None:
    """*Prepare*: Client environments that differ in one variable.
    *Do*: Key their account on a GitHub host and on a GitLab host.
    *Assert*: A forge's token (glab's ``OAUTH_TOKEN`` and ``CI_JOB_TOKEN``
      included), CI login switches or config folder (glab's ``LOCALAPPDATA``
      on Windows) changes only that forge's key; a shared home changes both; ``PATH`` changes neither.
    """
    from vibe.utils.session_environment import SessionEnvironment

    # Prepare
    base = {"GH_TOKEN": "g", "GITLAB_TOKEN": "l", "HOME": "/home/u", "PATH": "/a"}
    changed = {
        "GH_TOKEN": "g2",
        "GH_CONFIG_DIR": "/gh",
        "GITLAB_TOKEN": "l2",
        "GLAB_CONFIG_DIR": "/glab",
        "OAUTH_TOKEN": "o",
        "CI_JOB_TOKEN": "j",
        "GITLAB_CI": "true",
        "GLAB_ENABLE_CI_AUTOLOGIN": "true",
        "LOCALAPPDATA": "/local",
        "HOME": "/home/v",
        "PATH": "/b",
    }

    # Do
    def keys(variables: dict[str, str]) -> tuple[str, str]:
        environment = SessionEnvironment.from_client(variables)
        return (
            cache_module._account_key("github:github.com", environment),
            cache_module._account_key("gitlab:gitlab.com", environment),
        )

    base_keys = keys(base)
    differs = {
        name: tuple(
            one != other
            for one, other in zip(keys({**base, name: value}), base_keys, strict=True)
        )
        for name, value in changed.items()
    }

    # Assert
    assert differs == {
        "GH_TOKEN": (True, False),
        "GH_CONFIG_DIR": (True, False),
        "GITLAB_TOKEN": (False, True),
        "GLAB_CONFIG_DIR": (False, True),
        "OAUTH_TOKEN": (False, True),
        "CI_JOB_TOKEN": (False, True),
        "GITLAB_CI": (False, True),
        "GLAB_ENABLE_CI_AUTOLOGIN": (False, True),
        "LOCALAPPDATA": (False, True),
        "HOME": (True, True),
        "PATH": (False, False),
    }


@pytest.mark.asyncio
async def test_the_process_pause_follows_the_token_its_reads_use(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: The process started with one GitHub token in ``os.environ``,
      but its reads now use another (``.env`` edited since); a client reads
      with that newer token.
    *Do*: Hit the rate limit on a read of the process's own PR.
    *Assert*: The client, same account as the process's reads, is paused.
    """
    import vibe.utils.api_keys as api_keys_module
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "loaded at start")
    monkeypatch.setattr(
        api_keys_module, "child_process_environ", lambda: {"GH_TOKEN": "now"}
    )
    client = SessionEnvironment.from_client({"GH_TOKEN": "now"})
    _Owner(cache).watch("s1", 1)
    github.error = RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0)

    # Do
    await _pass(cache)

    # Assert
    with using_session_environment(client):
        assert cache.paused(_details(1)) is True


@pytest.mark.asyncio
async def test_the_process_account_is_keyed_once_per_pass(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: The process and a client each watch PRs on one host; the
      process's reads take their environment from ``child_process_environ``
      (which reads ``.env``).
    *Do*: Run a pass, change the process's token, run another.
    *Assert*: Each pass reads the process's environment once, and the second
      keys the process's account with the new token.
    """
    import vibe.utils.api_keys as api_keys_module
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    _GitHub(monkeypatch)
    process_environ = {"GH_TOKEN": "first"}
    calls: list[str] = []

    def child_process_environ() -> dict[str, str]:
        calls.append(process_environ["GH_TOKEN"])
        return dict(process_environ)

    monkeypatch.setattr(api_keys_module, "child_process_environ", child_process_environ)
    _Owner(cache).watch("s1", 1, 2, 3)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "c"})):
        client = _Owner(cache)
    client.watch("s2", 4, 5)
    second = SessionEnvironment.from_client({"GH_TOKEN": "second"})

    # Do
    calls.clear()
    await _pass(cache)
    first_pass = list(calls)
    process_environ["GH_TOKEN"] = "second"
    calls.clear()
    await _pass(cache)

    # Assert
    assert first_pass == ["first"]
    assert calls == ["second"]
    assert cache._account("github:github.com", None) == cache._account(
        "github:github.com", second
    )


@pytest.mark.asyncio
async def test_the_process_account_is_keyed_afresh_once_nothing_is_watched(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: The process watches a PR and a pass keys its account; then
      it stops watching, which stops the passes.
    *Do*: Change the process's token, then key its account.
    *Assert*: The key uses the new token, not the one kept from the last pass.
    """
    import vibe.utils.api_keys as api_keys_module
    from vibe.utils.session_environment import SessionEnvironment

    # Prepare
    _GitHub(monkeypatch)
    process_environ = {"GH_TOKEN": "first"}
    monkeypatch.setattr(
        api_keys_module, "child_process_environ", lambda: dict(process_environ)
    )
    owner = _Owner(cache)
    owner.watch("s1", 1)
    await _pass(cache)
    cache.unwatch_all(owner)

    # Do
    process_environ["GH_TOKEN"] = "second"
    account = cache._account("github:github.com", None)

    # Assert
    assert account == cache_module._account_key(
        "github:github.com", SessionEnvironment.from_client({"GH_TOKEN": "second"})
    )


@pytest.mark.asyncio
async def test_a_reads_quota_and_pause_go_to_the_account_it_was_keyed_with(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: The process's token changes while one of its reads runs
      outside a pass (``.env`` edited mid-read); the read hits the rate limit.
    *Do*: Read the PR now.
    *Assert*: The pause lands on the account the read started with, not on
      the one the token changed to.
    """
    import vibe.utils.api_keys as api_keys_module
    from vibe.utils.session_environment import SessionEnvironment

    # Prepare
    github = _GitHub(monkeypatch)
    # Read for the pause check, when the read starts, then after the edit.
    tokens = iter(["checked", "before", "after"])
    current = {"GH_TOKEN": "checked"}

    def child_process_environ() -> dict[str, str]:
        current["GH_TOKEN"] = next(tokens, "after")
        return dict(current)

    monkeypatch.setattr(api_keys_module, "child_process_environ", child_process_environ)
    github.error = RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0)

    # Do
    await cache.read_now(_key(1), _details(1))

    # Assert
    def paused(token: str) -> bool:
        account = cache_module._account_key(
            "github:github.com", SessionEnvironment.from_client({"GH_TOKEN": token})
        )
        host = cache._hosts.get(("github:github.com", account))
        return host is not None and host.paused_until > 0

    assert (paused("before"), paused("after")) == (True, False)


def test_a_pause_reads_the_process_environment_outside_the_hosts_lock(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Outside a pass, so the process's account is keyed afresh;
      reading its environment (``.env``) records whether the hosts lock is
      held.
    *Do*: Record a rate limit for the process's own account.
    *Assert*: The environment was read without the lock held, and the pause
      is recorded.
    """
    import vibe.utils.api_keys as api_keys_module

    # Prepare
    held: list[bool] = []

    def child_process_environ() -> dict[str, str]:
        held.append(cache._hosts_lock.locked())
        return {"GH_TOKEN": "process"}

    monkeypatch.setattr(api_keys_module, "child_process_environ", child_process_environ)

    # Do
    cache._pause(
        "github:github.com",
        RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0),
    )

    # Assert
    assert held == [False]
    assert cache._known_host(_details(1), None).paused_until > 0


@pytest.mark.asyncio
async def test_the_pause_and_quota_hold_no_token(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A client with a GitHub token watches a PR; its read records
      the quota, and a second one hits the rate limit.
    *Do*: Read what the cache keeps for the host and the pause log.
    *Assert*: Neither the host state nor the log holds the token.
    """
    import logging

    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    held = "never-logged-789"
    github = _GitHub(monkeypatch)
    github.quota = GitHubQuota(remaining=4000, limit=5000, reset_at=4_102_444_800.0)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": held})):
        _Owner(cache).watch("s1", 1)
    await _pass(cache)
    github.error = RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0)
    cache.refresh([_key(1)], full=True)
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logging.getLogger("vibe").addHandler(handler)
    try:
        await _pass(cache)
    finally:
        logging.getLogger("vibe").removeHandler(handler)

    # Do
    kept = repr(cache._hosts)
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in records)

    # Assert
    assert "Pull request reads paused after a rate limit" in logged
    assert len(cache._hosts) == 1
    assert held not in kept
    assert held not in logged


@pytest.mark.asyncio
async def test_a_rate_limited_auto_merge_pauses_only_that_clients_account(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two clients with different GitHub tokens; client A's token
      is rate limited when it turns auto-merge on.
    *Do*: Client A turns auto-merge on, then client B does, then A again.
    *Assert*: B's change runs with B's token; A's second change is refused
      until its reset without running ``gh``.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        session_environ,
        using_session_environment,
    )

    # Prepare
    _GitHub(monkeypatch)
    changes: list[str | None] = []

    def set_auto_merge(gh_path, host, ref, *, enabled):
        token = session_environ().get("GH_TOKEN")
        changes.append(token)
        if token == "a":
            raise RateLimitedSyncError("rate limited", reset_at=4_102_444_800.0)

    monkeypatch.setattr(cache_module, "set_github_auto_merge", set_auto_merge)
    client_a = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    client_b = SessionEnvironment.from_client({"GH_TOKEN": "b"})

    # Do
    with using_session_environment(client_a):
        with pytest.raises(RateLimitedSyncError):
            await cache.set_auto_merge(_key(1), _details(1), enabled=True)
    with using_session_environment(client_b):
        read = await cache.set_auto_merge(_key(1), _details(1), enabled=True)
    with using_session_environment(client_a):
        with pytest.raises(RateLimitedSyncError):
            await cache.set_auto_merge(_key(1), _details(1), enabled=True)

    # Assert
    assert changes == ["a", "b"]
    assert read is not None


def test_a_rate_limited_client_is_paused_and_another_is_not(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Client A's GitHub token is paused on github.com.
    *Do*: Ask whether reads are paused, as A and as client B.
    *Assert*: A is paused; B, on another token, is not.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    client_a = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    client_b = SessionEnvironment.from_client({"GH_TOKEN": "b"})
    cache._host_state(
        "github:github.com", cache._account("github:github.com", client_a)
    ).paused_until = 4_102_444_800.0

    # Do
    with using_session_environment(client_a):
        a_paused = cache.paused(_details(1))
    with using_session_environment(client_b):
        b_paused = cache.paused(_details(1))

    # Assert
    assert a_paused
    assert not b_paused


@pytest.mark.asyncio
async def test_a_failed_read_now_is_heard_only_by_the_clients_environment(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two clients with different GitHub tokens watch the same PR;
      client A's token cannot read it.
    *Do*: Client A reads the PR now (a new artifact).
    *Assert*: A hears its failure; B hears nothing.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        session_environ,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    checks, full = github.checks, github.full

    def failing_for_a(read):
        def wrapped(*args, **kwargs):
            if session_environ().get("GH_TOKEN") == "a":
                raise ForgeSyncError("gh failed")
            return read(*args, **kwargs)

        return wrapped

    monkeypatch.setattr(cache_module, "read_github_checks", failing_for_a(checks))
    monkeypatch.setattr(cache_module, "read_github_pull_requests", failing_for_a(full))
    client_a_env = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    with using_session_environment(client_a_env):
        client_a = _Owner(cache)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "b"})):
        client_b = _Owner(cache)
    client_a.watch("s1", 1)
    client_b.watch("s2", 1)
    client_a.reads.clear()
    client_b.reads.clear()

    # Do
    with using_session_environment(client_a_env):
        read = await cache.read_now(_key(1), _details(1))

    # Assert
    assert read is None
    assert client_a.states() == [("ForgeSyncError", False)]
    assert client_b.states() == []


def _tokens_held(cache: PullRequestCache, *tokens: str) -> set[str]:
    """Which of these clients' GitHub tokens the cache keeps host state for."""
    from vibe.utils.session_environment import SessionEnvironment

    return {
        token
        for token in tokens
        for host_key, account in cache._hosts
        if cache_module._account_key(
            host_key, SessionEnvironment.from_client({"GH_TOKEN": token})
        )
        == account
    }


@pytest.mark.asyncio
async def test_a_departed_clients_token_leaves_the_cache(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two clients with different GitHub tokens each watch a PR;
      a pass reads both and records each account's quota.
    *Do*: Release client A (it disconnected).
    *Assert*: The cache keeps no host state with A's token; B's stays.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    github.quota = GitHubQuota(remaining=4000, limit=5000, reset_at=4_102_444_800.0)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "a"})):
        client_a = _Owner(cache)
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "b"})):
        client_b = _Owner(cache)
    client_a.watch("s1", 1)
    client_b.watch("s2", 2)
    await _pass(cache)
    assert _tokens_held(cache, "a", "b") == {"a", "b"}

    # Do
    cache.release(client_a)

    # Assert
    assert _tokens_held(cache, "a", "b") == {"b"}


@pytest.mark.asyncio
async def test_a_departed_clients_pause_lasts_until_its_end(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Client A's token is rate limited for a fraction of a second.
    *Do*: Release A, then wait for the end of the pause.
    *Assert*: A stays paused until the end (a client back at once would hit
      the limit again); then the cache keeps nothing of A.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    client_a_env = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    with using_session_environment(client_a_env):
        client_a = _Owner(cache)
    client_a.watch("s1", 1)
    # The pause ends one second after the reset: 0.3 s from now.
    github.error = RateLimitedSyncError("rate limited", reset_at=time.time() - 0.7)
    await _pass(cache)

    # Do
    cache.release(client_a)
    with using_session_environment(client_a_env):
        paused_after_release = cache.paused(_details(1))
    deadline = time.monotonic() + 5.0
    while cache._hosts and time.monotonic() < deadline:
        await asyncio.sleep(0.05)

    # Assert
    assert paused_after_release
    assert cache._hosts == {}
    assert cache._forget_timer is None or cache._forget_timer.cancelled()


@pytest.mark.asyncio
async def test_a_cancelled_read_that_ends_in_a_rate_limit_is_forgotten(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Client A reads a PR now; its ``gh`` call hangs, then hits
      a rate limit that pauses A for a fraction of a second.
    *Do*: Cancel the read (A disconnected) and release A while the reader
      thread still runs; then let the thread end.
    *Assert*: The pause the thread records after A left is kept until its
      end, then forgotten: no token of A stays.
    """
    import threading

    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    _GitHub(monkeypatch)
    started = threading.Event()
    gate = threading.Event()

    def hanging_read(*args, **kwargs):
        started.set()
        gate.wait(5.0)
        # The pause ends one second after the reset: 0.3 s from now.
        raise RateLimitedSyncError("rate limited", reset_at=time.time() - 0.7)

    monkeypatch.setattr(cache_module, "read_github_checks", hanging_read)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", hanging_read)
    client_a_env = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    with using_session_environment(client_a_env):
        client_a = _Owner(cache)
        read = asyncio.create_task(cache.read_now(_key(1), _details(1)))
    assert await asyncio.to_thread(started.wait, 5.0)

    # Do
    read.cancel()
    with suppress(asyncio.CancelledError):
        await read
    cache.release(client_a)
    gate.set()
    deadline = time.monotonic() + 5.0
    while cache._forget_timer is None and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    held_during_pause = _tokens_held(cache, "a")
    while cache._hosts and time.monotonic() < deadline:
        await asyncio.sleep(0.05)

    # Assert
    assert held_during_pause == {"a"}
    assert _tokens_held(cache, "a") == set()


@pytest.mark.asyncio
async def test_a_client_that_owns_nothing_leaves_no_host_state(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A client with a GitHub token that owns no watches.
    *Do*: It asks whether its reads are paused, then reads a PR now.
    *Assert*: The cache keeps no host state for it.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    github = _GitHub(monkeypatch)
    github.quota = GitHubQuota(remaining=4000, limit=5000, reset_at=4_102_444_800.0)

    # Do
    with using_session_environment(SessionEnvironment.from_client({"GH_TOKEN": "c"})):
        paused = cache.paused(_details(1))
        read = await cache.read_now(_key(1), _details(1))

    # Assert
    assert not paused
    assert read is not None
    assert cache._hosts == {}


@pytest.mark.asyncio
async def test_a_pass_forgets_an_account_whose_pause_ended(
    cache: PullRequestCache,
) -> None:
    """*Prepare*: The cache holds the ended pause of a client that left (its
      timer never ran: no loop was running then).
    *Do*: Run a refresh pass with nothing to read.
    *Assert*: The pass forgets it.
    """
    from vibe.utils.session_environment import SessionEnvironment

    # Prepare
    departed = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    cache._host_state(
        "github:github.com", cache._account("github:github.com", departed)
    ).paused_until = time.time() - 1

    # Do
    await _pass(cache)

    # Assert
    assert cache._hosts == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("close", ["aclose", "close_pull_request_cache"])
async def test_closing_the_cache_cancels_its_forget_timer(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch, close: str
) -> None:
    """*Prepare*: A departed client's pause runs until 2100: a timer waits
      to forget it.
    *Do*: Close the cache (``ProcessServices.close`` calls
      ``close_pull_request_cache``).
    *Assert*: The timer is cancelled.
    """
    from vibe.utils.session_environment import SessionEnvironment

    # Prepare
    # The running loop's cache, as ``pull_request_cache()`` returns it.
    monkeypatch.setitem(cache_module._CACHES, asyncio.get_running_loop(), cache)
    departed = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    cache._host_state(
        "github:github.com", cache._account("github:github.com", departed)
    ).paused_until = 4_102_444_800.0
    cache.release(object())
    timer = cache._forget_timer
    assert timer is not None

    # Do
    if close == "aclose":
        await cache.aclose()
    else:
        await close_pull_request_cache()

    # Assert
    assert timer.cancelled()
    assert cache._forget_timer is None


@pytest.mark.asyncio
async def test_closing_during_a_pass_leaves_no_forget_timer(
    cache: PullRequestCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A departed client's pause runs until 2100, and the refresh
      task is in a pass.
    *Do*: Close the cache.
    *Assert*: The pass's end, which arms the timer again, does not outlive
      the close: no timer is left.
    """
    from vibe.utils.session_environment import SessionEnvironment

    # Prepare
    departed = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    cache._host_state(
        "github:github.com", cache._account("github:github.com", departed)
    ).paused_until = 4_102_444_800.0
    in_pass = asyncio.Event()

    async def read_due() -> None:
        in_pass.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(cache, "_read_due", read_due)
    cache._task = asyncio.create_task(cache._run())
    await in_pass.wait()

    # Do
    await cache.aclose()

    # Assert
    assert cache._forget_timer is None


@pytest.mark.asyncio
async def test_closing_without_a_cache_creates_none() -> None:
    """*Do*: Close the cache of a loop that never used one.
    *Assert*: No cache was created for it.
    """
    # Do
    await close_pull_request_cache()

    # Assert
    assert asyncio.get_running_loop() not in cache_module._CACHES


@pytest.mark.parametrize(
    ("age", "recent"), [(0.0, True), (61.0, False), (-10.0, False)]
)
def test_an_entry_counts_as_read_recently_within_the_refresh_interval(
    age: float, recent: bool
) -> None:
    read_at = datetime.fromtimestamp(time.time() - age, UTC).isoformat()
    entry = CachedPullRequest(
        external_key=_key(1),
        snapshot=_snapshot(),
        read_at=read_at,
        full_read_at=read_at,
    )

    assert read_recently(entry) is recent
