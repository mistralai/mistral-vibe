from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from git import Repo
import pytest

from vibe.app_server import (
    _unified_harness_backend_adapter as adapter_module,
    _unified_subscriptions as subscriptions_module,
)
from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._pull_request_cache import CachedPullRequest, Read
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_subscriptions import (
    SessionSubscriptions,
    SubscriptionStoreError,
    read_stored_subscriptions,
)
from vibe.app_server._stored_subscriptions import (
    list_stored_subscriptions,
    set_stored_session_archived,
    set_stored_subscription,
)
from vibe.app_server._subscription_attention import (
    SubscriptionAttention,
    pending_events,
)
from vibe.app_server._subscription_index import subscription_index
from vibe.app_server._subscription_index_rebuild import SubscriptionIndexRebuild
from vibe.app_server._subscription_jobs import scan_sessions
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server._unified_subscriptions import (
    SubscriptionsAdapter,
    wake_turns_since_user,
)
from vibe.app_server.events import ClientProjection, SubscriptionsUpdated
from vibe.app_server.models import IdleSessionStatus, PublicSession, PublicSessionState
from vibe.app_server.protocol import (
    Notification,
    ProtocolErrorCode,
    PublicSubscription,
    SubscriptionsSetParams,
    SubscriptionsUpdatedParams,
)
from vibe.core.git.forge_sync import (
    PullRequestActivity,
    PullRequestSnapshot,
    ReviewComment,
    ReviewThread,
)
from vibe.core.session.artifacts import (
    ChecksSummary,
    CheckStatus,
    GitHubPullRequestDetails,
)

KEY = "github.com/o/r/pull/1"
KEY2 = "github.com/o/r/pull/2"


async def _nothing() -> None:
    pass


def _details(number: int = 1) -> GitHubPullRequestDetails:
    return GitHubPullRequestDetails(
        repo_host="github.com",
        repo_owner="o",
        repo_name="r",
        pull_request_number=number,
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        state="open",
        provider_created_at=None,
        provider_updated_at=None,
        provider_closed_at=None,
        provider_merged_at=None,
        merge_commit_sha=None,
    )


def _snapshot(
    *,
    failing: tuple[str, ...] = ("lint",),
    conflicting: bool = False,
    comments: tuple[ReviewComment, ...] = (),
    head_sha: str = "abc123",
) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        state="open",
        title="Fix login",
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        source_repository="o/r",
        checks=ChecksSummary(
            state="fail",
            checked_at="T",
            checks=[CheckStatus(name=name, status="fail", url="") for name in failing],
        ),
        merge_status="conflicting" if conflicting else "mergeable",
        activity=PullRequestActivity(
            head_sha=head_sha,
            threads=(ReviewThread(resolved=False, comments=comments),)
            if comments
            else (),
        ),
    )


def _comment(comment_id: int, association: str) -> ReviewComment:
    return ReviewComment(
        id=comment_id,
        body="Please rename this.",
        url=f"https://github.com/o/r/pull/1#discussion_r{comment_id}",
        author_login="someone",
        author_type="User",
        author_association=association,
    )


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.history: list[dict[str, object]] = []
        self.entries_per_wake = 1
        self.busy = False

    def start_event_turn(self, params: Any) -> bool:
        assert params.as_context is True
        [marker] = params.user_display_content.content
        self.calls.append(("start", f"{marker['eventKind']}: {params.message[0].text}"))
        if self.busy:
            return False
        turn_id = f"wake-{len(self.history)}"
        self.history.append({
            "id": f"context-{turn_id}",
            "type": "message",
            "role": "user",
            "source": "harness",
            "turnId": turn_id,
            "userDisplayContent": {"content": [marker]},
        })
        self.history.extend(
            {"type": "message", "role": "assistant", "turnId": turn_id}
            for _ in range(self.entries_per_wake)
        )
        return True

    def user_turn(self, turn_id: str, *, from_session: bool = False) -> None:
        self.history.append({
            "id": f"user-{turn_id}",
            "type": "message",
            "role": "user",
            "source": "turn_start",
            "turnId": turn_id,
            **(
                {
                    "userDisplayContent": {
                        "content": [
                            {"type": "vibe.session_message", "sessionId": "peer"}
                        ]
                    }
                }
                if from_session
                else {}
            ),
        })


class _Services:
    def __init__(self) -> None:
        self.notified: list[tuple[str, Any]] = []

    async def notify(self, method: str, params: Any) -> None:
        self.notified.append((method, params))


class _Adapter(SubscriptionsAdapter):
    def __init__(self, storage_root: Path, session_id: str = "s1") -> None:
        self._id = session_id
        self._closed = False
        self._storage_root = str(storage_root)
        self._session = cast(Any, _Session())
        self._metadata = None
        self._artifact_service = cast(
            Any, SimpleNamespace(watched=lambda: [(KEY, _details())])
        )
        self._services = cast(Any, _Services())
        self._worktree_trust_store = cast(Any, None)
        self._pending_startup_notices = []
        self._subscriptions = SessionSubscriptions(
            self._session_dir() / "subscriptions.json", persistent=lambda: True
        )
        self._subscriptions_lock = asyncio.Lock()
        self._last_subscriptions_update = None
        self._subscription_tasks = set()
        self._subscriptions_offered = False
        self._stop_following_config = None
        self._carried_from = None
        self._carried_elsewhere = lambda: False
        self._budget_scan = None
        self.windows_read: list[int] = []
        self.reads_the_pull_request_cache = False
        self.config_changes = ConfigChanges()
        self.enabled = True
        self.auto_fix = True
        self.desktop = True
        self.local_runtime = True
        self.prepare: Callable[[], Awaitable[None]] | None = None
        self.after_start: Callable[[], Awaitable[None]] = _nothing

    @property
    def session_id(self) -> str:
        return self._id

    def _config_changes(self) -> ConfigChanges:
        return self.config_changes

    @property
    def cwd(self) -> str | None:
        return "/repo"

    def _session_dir(self) -> Path:
        return Path(self._storage_root) / "unified" / self._id

    def _persists_to_disk(self) -> bool:
        return True

    def _subscriptions_config(self) -> Any:
        return SimpleNamespace(
            enable_pr_monitoring=self.enabled,
            experimental_enable_pr_auto_fix=self.auto_fix,
        )

    def _runs_in_desktop(self) -> bool:
        return self.desktop

    def _runs_on_local_runtime(self) -> bool:
        return self.local_runtime

    async def _auto_fixable(self) -> list[str]:
        # The PR cache is not read in most tests: every PR is offered.
        if self.reads_the_pull_request_cache:
            return await subscriptions_module.SubscriptionsAdapter._auto_fixable(self)
        return [key for key, _routing in self._pull_request_keys()]

    async def _recent_user_messages(
        self, window: int
    ) -> tuple[list[Mapping[str, object]], bool]:
        self.windows_read.append(window)
        history = self.fake_session.history
        latest = history[-window:]
        return [
            entry
            for entry in latest
            if entry.get("type") == "message" and entry.get("role") == "user"
        ], len(history) > window

    async def _prepare_subscription_turn(self) -> None:
        if self.prepare is not None:
            await self.prepare()

    async def _start_subscription_turn(
        self, params: Any
    ) -> Callable[[], Awaitable[None]] | None:
        if not self.fake_session.start_event_turn(params):
            return None
        return self.after_start

    @property
    def calls(self) -> list[tuple[str, str]]:
        return cast(_Session, self._session).calls

    @property
    def fake_session(self) -> _Session:
        return cast(_Session, self._session)

    @property
    def notified(self) -> list[tuple[str, Any]]:
        return cast(_Services, self._services).notified


@pytest.fixture
def on_branch(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    checkout = {"matches": True}
    monkeypatch.setattr(
        subscriptions_module,
        "_checkout_matches",
        lambda _cwd, _snapshot, _trust: checkout["matches"],
    )
    return checkout


async def _subscribed(tmp_path: Path, session_id: str = "s1") -> _Adapter:
    adapter = _Adapter(tmp_path, session_id)
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id=session_id, external_key=KEY, enabled=True)
    )
    adapter.notified.clear()
    return adapter


def _subscription_id(adapter: _Adapter) -> str:
    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    return subscription.id


@pytest.mark.asyncio
async def test_new_events_start_one_context_turn_then_are_recorded(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    await adapter._evaluate_subscription(KEY, _snapshot(conflicting=True))

    [(call, text)] = adapter.calls
    assert call == "start"
    assert text.startswith("pull_request.check_failed: A CI check failed")
    assert "conflict" in text.casefold()
    stored = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )[0]
    assert set(stored.ledger) == {"check_failed:abc123:lint", "conflicting:abc123"}
    # Nothing a client shows changed.
    assert adapter.notified == []


@pytest.mark.asyncio
async def test_one_wake_turn_takes_a_bounded_batch_and_leaves_the_rest_for_later(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    many = _snapshot(
        failing=(), comments=tuple(_comment(index, "MEMBER") for index in range(1, 31))
    )

    await adapter._evaluate_subscription(KEY, many)
    first = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )[0]
    await adapter._evaluate_subscription(KEY, many)
    second = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )[0]

    assert [call[0] for call in adapter.calls] == ["start", "start"]
    assert len(first.ledger) == 20
    assert len(second.ledger) == 30


@pytest.mark.asyncio
async def test_no_turn_starts_once_auto_fix_is_unavailable(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.auto_fix = False

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert adapter.calls == []


@pytest.mark.asyncio
async def test_an_event_is_delivered_once_however_often_it_is_read(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    await adapter._evaluate_subscription(KEY, _snapshot())
    adapter.calls.clear()

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert adapter.calls == []


@pytest.mark.asyncio
async def test_the_first_turn_waits_leave_the_index_to_other_writers(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    async def claim_another_pull_request() -> None:
        await asyncio.wait_for(subscription_index().claim("s2", "other"), timeout=1)

    adapter.prepare = claim_another_pull_request

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert len(adapter.calls) == 1
    assert (await subscription_index().owners())["other"] == "s2"


@pytest.mark.asyncio
async def test_a_wake_turn_that_saves_the_session_claims_after_the_ownership_check(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    async def save_and_claim() -> None:
        await asyncio.wait_for(subscription_index().claim("s1", KEY), timeout=1)

    adapter.after_start = save_and_claim

    await asyncio.wait_for(adapter._evaluate_subscription(KEY, _snapshot()), timeout=5)

    assert len(adapter.calls) == 1
    assert (await subscription_index().owners())[KEY] == "s1"
    stored = read_stored_subscriptions(
        tmp_path / "unified" / "s1" / "subscriptions.json"
    )[0]
    assert stored.ledger


@pytest.mark.asyncio
async def test_a_wake_turn_whose_save_failed_still_delivers_its_events(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    async def failing_save() -> None:
        raise SubscriptionStoreError("disk full")

    adapter.after_start = failing_save
    with pytest.raises(SubscriptionStoreError):
        await adapter._deliver_events(KEY, _snapshot())
    adapter.after_start = _nothing

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_an_event_whose_ledger_write_failed_starts_a_turn_again(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = await _subscribed(tmp_path)
    record = adapter._subscriptions.record

    async def failing_record(*args: Any, **kwargs: Any) -> Any:
        raise SubscriptionStoreError("disk full")

    monkeypatch.setattr(adapter._subscriptions, "record", failing_record)
    await adapter._evaluate_subscription(KEY, _snapshot())
    monkeypatch.setattr(adapter._subscriptions, "record", record)

    await adapter._evaluate_subscription(KEY, _snapshot())

    first, replayed = adapter.calls
    assert first == replayed


@pytest.mark.asyncio
async def test_events_that_find_the_session_busy_wait_unrecorded_for_its_next_turn(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.busy = True

    await adapter._evaluate_subscription(KEY, _snapshot())
    busy = adapter._subscriptions.find(KEY)
    adapter.fake_session.busy = False
    await adapter._evaluate_subscription(KEY, _snapshot())

    assert busy is not None
    assert busy.ledger == {}
    assert [call[0] for call in adapter.calls] == ["start", "start"]
    delivered = adapter._subscriptions.find(KEY)
    assert delivered is not None
    assert set(delivered.ledger) == {"check_failed:abc123:lint"}


@pytest.mark.asyncio
async def test_an_untrusted_comment_is_recorded_and_never_delivered(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    await adapter._evaluate_subscription(
        KEY, _snapshot(failing=(), comments=(_comment(7, "NONE"),))
    )

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert adapter.calls == []
    assert subscription.ledger["review_comment:7"].outcome == "skipped_untrusted"


@pytest.mark.asyncio
async def test_a_session_off_the_pull_request_branch_pauses(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False

    await adapter._evaluate_subscription(KEY, _snapshot())

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert adapter.calls == []
    assert (subscription.state, subscription.pause_reason) == (
        "paused",
        "checkout_mismatch",
    )
    assert subscription.ledger == {}
    # Still read: the next reads tell when the checkout is back.
    assert await subscription_index().subscribed_external_keys() == frozenset({KEY})
    [(method, params)] = adapter.notified
    assert method == "subscriptions/updated"
    assert params.subscriptions[0].pause_reason == "checkout_mismatch"


@pytest.mark.asyncio
async def test_a_branch_checked_out_while_the_wake_turn_waits_pauses_it(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)

    async def switch_branch() -> None:
        on_branch["matches"] = False

    adapter.prepare = switch_branch

    await adapter._evaluate_subscription(KEY, _snapshot())

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert adapter.calls == []
    assert subscription.pause_reason == "checkout_mismatch"
    assert subscription.ledger == {}


@pytest.mark.asyncio
async def test_a_checkout_pause_lifts_once_the_checkout_matches_again(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    await adapter._evaluate_subscription(KEY, _snapshot())
    await adapter._evaluate_subscription(KEY, _snapshot())
    woken_while_off_branch = adapter.calls.copy()
    on_branch["matches"] = True

    await adapter._evaluate_subscription(KEY, _snapshot())

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert woken_while_off_branch == []
    assert [call[0] for call in adapter.calls] == ["start"]
    assert (subscription.state, subscription.pause_reason) == ("active", None)
    assert await subscription_index().subscribed_external_keys() == frozenset({KEY})


@pytest.mark.asyncio
async def test_a_checkout_pause_lifts_on_a_read_with_no_new_event(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    await adapter._evaluate_subscription(KEY, _snapshot())
    on_branch["matches"] = True

    await adapter._evaluate_subscription(KEY, _snapshot(failing=()))

    subscription = adapter._subscriptions.find(KEY)
    assert subscription is not None
    assert adapter.calls == []
    assert (subscription.state, subscription.pause_reason) == ("active", None)


@pytest.mark.asyncio
async def test_an_unloaded_session_paused_for_its_checkout_still_asks_for_attention(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    on_branch["matches"] = False
    await adapter._evaluate_subscription(KEY, _snapshot())

    pending = await pending_events(adapter._session_dir(), KEY, _snapshot())

    assert pending == frozenset({"check_failed:abc123:lint"})


@pytest.mark.asyncio
async def test_auto_fix_turned_off_and_on_while_a_session_is_open_follows(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.start_subscriptions()
    await asyncio.gather(*adapter._subscription_tasks)
    adapter.notified.clear()

    for auto_fix in (False, True):
        adapter.auto_fix = auto_fix
        adapter.config_changes.publish()
        await asyncio.gather(*adapter._subscription_tasks)

    assert [(method, params.available) for method, params in adapter.notified] == [
        ("subscriptions/updated", False),
        ("subscriptions/updated", True),
    ]


@pytest.mark.asyncio
async def test_three_wakes_in_a_row_pause_until_the_user_writes(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.calls.clear()

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))
    spent = await adapter.list_subscriptions(cast(Any, None))
    [stored_pause] = read_stored_subscriptions(
        adapter._session_dir() / "subscriptions.json"
    )
    # A message another session sent is not the user writing.
    adapter.fake_session.user_turn("peer", from_session=True)
    await adapter._after_turn(completed=True)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))
    still_spent = adapter.calls.copy()
    adapter.fake_session.user_turn("user")
    await adapter._after_turn(completed=True)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))
    resumed = await adapter.list_subscriptions(cast(Any, None))

    assert spent.subscriptions[0].pause_reason == "budget_exhausted"
    assert (stored_pause.state, stored_pause.pause_reason) == (
        "paused",
        "budget_exhausted",
    )
    assert still_spent == []
    assert [call[0] for call in adapter.calls] == ["start"]
    assert (resumed.subscriptions[0].state, resumed.subscriptions[0].pause_reason) == (
        "active",
        None,
    )
    stored = adapter._subscriptions.find(KEY)
    assert stored is not None
    assert (stored.state, stored.pause_reason) == ("active", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("completed", "woken"), [(True, 1), (False, 0)])
async def test_only_a_completed_turn_delivers_the_events_read_meanwhile(
    tmp_path: Path,
    on_branch: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    completed: bool,
    woken: int,
) -> None:
    adapter = await _subscribed(tmp_path)
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    adapter.calls.clear()
    read_during_the_turn = CachedPullRequest(
        external_key=KEY,
        snapshot=_snapshot(head_sha="a2"),
        read_at="T",
        full_read_at="T",
    )
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda _key: read_during_the_turn, set_subscribed=lambda _keys: None
        ),
    )

    await adapter._after_turn(completed=completed)
    await asyncio.gather(*adapter._subscription_tasks)

    assert len(adapter.calls) == woken


@pytest.mark.asyncio
async def test_long_wake_turns_still_spend_the_budget(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.user_turn("first")
    adapter.fake_session.entries_per_wake = 120
    for head_sha in ("a1", "a2", "a3"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.calls.clear()

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))

    assert adapter.calls == []
    paused = adapter._subscriptions.find(KEY)
    assert paused is not None
    assert (paused.state, paused.pause_reason) == ("paused", "budget_exhausted")


@pytest.mark.asyncio
async def test_the_budget_reads_only_the_history_since_its_last_scan(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.user_turn("first")
    adapter.fake_session.history.extend(
        {"id": f"answer-{index}", "type": "message", "role": "assistant"}
        for index in range(300)
    )
    adapter.fake_session.user_turn("peer", from_session=True)
    adapter.fake_session.entries_per_wake = 60
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    assert adapter.windows_read == [200, 400]
    adapter.windows_read.clear()

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a2"))
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a3"))
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a4"))

    assert adapter.windows_read == [200, 200, 200]
    assert [call[0] for call in adapter.calls] == ["start", "start", "start"]


@pytest.mark.asyncio
async def test_no_user_message_in_reach_counts_as_spent(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter.fake_session.user_turn("first")
    adapter.fake_session.entries_per_wake = 4000
    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a1"))
    adapter.calls.clear()

    await adapter._evaluate_subscription(KEY, _snapshot(head_sha="a2"))

    assert adapter.calls == []


@pytest.mark.asyncio
async def test_a_spent_session_starts_nothing_until_the_user_writes(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = await _subscribed(tmp_path)
    for head_sha in ("a1", "a2", "a3", "a4"):
        await adapter._evaluate_subscription(KEY, _snapshot(head_sha=head_sha))
    adapter.calls.clear()
    read_while_unloaded = CachedPullRequest(
        external_key=KEY,
        snapshot=_snapshot(head_sha="a5"),
        read_at="T",
        full_read_at="T",
    )
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda _key: read_while_unloaded, set_subscribed=lambda _keys: None
        ),
    )
    reloaded = _Adapter(tmp_path)
    reloaded._session = adapter._session
    await reloaded.restore_subscriptions()

    await reloaded._load_subscriptions()
    await asyncio.gather(*reloaded._subscription_tasks)
    woken_while_spent = adapter.calls.copy()
    reloaded.fake_session.user_turn("user")
    await reloaded._load_subscriptions()
    await asyncio.gather(*reloaded._subscription_tasks)

    assert woken_while_spent == []
    assert [call[0] for call in adapter.calls] == ["start"]


@pytest.mark.asyncio
async def test_a_corrupt_store_pauses_each_pull_request_and_tells_the_user(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    (tmp_path / "unified" / "s1" / "subscriptions.json").write_text("not-json")
    restored = _Adapter(tmp_path)
    restored._session = adapter._session

    await restored.restore_subscriptions()

    [subscription] = restored._subscriptions.snapshot()
    assert (
        subscription.external_key,
        subscription.enabled,
        subscription.state,
        subscription.pause_reason,
    ) == (KEY, False, "paused", "store_corrupt")
    [(notice, level)] = restored._pending_startup_notices
    assert level == "warning"
    quarantined = Path(notice.rsplit(" preserved at ", 1)[1].removesuffix("."))
    assert quarantined.read_text() == "not-json"


def _wake(turn_id: str) -> list[dict[str, object]]:
    return [
        {
            "type": "message",
            "role": "user",
            "source": "harness",
            "turnId": turn_id,
            "userDisplayContent": {
                "content": [{"type": "vibe.subscription_event", "eventKind": "ci"}]
            },
        },
        {"type": "message", "role": "assistant", "turnId": turn_id},
    ]


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        pytest.param([], (0, False), id="empty"),
        pytest.param(
            [
                *_wake("w1"),
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "u",
                },
                {"type": "message", "role": "assistant", "turnId": "u"},
                *_wake("w2"),
            ],
            (1, True),
            id="since-the-user-wrote",
        ),
        pytest.param(
            [
                *_wake("w1"),
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "loop",
                    "userDisplayContent": {
                        "content": [{"type": "vibe.scheduled_loop"}]
                    },
                },
                *_wake("w2"),
            ],
            (2, False),
            id="a-scheduled-loop-is-not-the-user",
        ),
        pytest.param(
            [
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "u",
                },
                *_wake("w1"),
                {"type": "message", "role": "assistant", "turnId": "continuation"},
                {"type": "message", "role": "assistant", "turnId": "retry"},
            ],
            (1, True),
            id="a-turn-without-input-is-not-a-wake",
        ),
    ],
)
def test_wake_turns_count_the_auto_fix_turns_since_the_user_wrote(
    entries: list[dict[str, object]], expected: tuple[int, bool]
) -> None:
    assert wake_turns_since_user(entries) == expected


@pytest.mark.asyncio
async def test_archiving_takes_the_session_out_of_the_index(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    index = subscription_index()

    await adapter.subscriptions_archive_changed(archived=True)
    archived = await index.subscribed_sessions()
    await set_stored_session_archived(adapter._session_dir(), archived=False)
    unarchived = await index.subscribed_sessions()

    assert archived == {}
    assert unarchived == {"s1": frozenset({KEY})}


@pytest.mark.asyncio
async def test_an_archived_session_delivers_nothing(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    adapter._metadata = cast(Any, SimpleNamespace(archived_at="2026-11-03"))

    await adapter._evaluate_subscription(KEY, _snapshot())

    assert adapter.calls == []


@pytest.mark.asyncio
async def test_an_unloaded_session_shows_a_pull_request_another_session_took(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    listed_while_owned = await list_stored_subscriptions(
        adapter._session_dir(), available=True, auto_fixable=[KEY]
    )
    await subscription_index().claim("s2", KEY)

    listed = await list_stored_subscriptions(
        adapter._session_dir(), available=True, auto_fixable=[KEY]
    )

    assert [
        (item.enabled, item.state) for item in listed_while_owned.subscriptions
    ] == [(True, "active")]
    assert [
        (item.enabled, item.state, item.pause_reason) for item in listed.subscriptions
    ] == [(False, "paused", "superseded")]


@pytest.mark.asyncio
async def test_a_switch_the_index_refuses_leaves_the_choice_as_it_was(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path)
    subscription_index()._path.write_text(
        json.dumps({"format": "vibe.subscription-index/v2"})
    )

    with pytest.raises(SessionBackendError) as refused:
        await adapter.set_subscription(
            SubscriptionsSetParams(
                session_id=adapter.session_id, external_key=KEY, enabled=False
            )
        )

    assert refused.value.code is ProtocolErrorCode.INTERNAL_ERROR
    [stored] = read_stored_subscriptions(adapter._session_dir() / "subscriptions.json")
    assert stored.enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_switch_that_fails_to_save_leaves_the_owner_as_it_was(
    tmp_path: Path,
    on_branch: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    owner = await _subscribed(tmp_path, "s1")
    switched = owner if not enabled else await _subscribed(tmp_path, "s2")
    if enabled:
        await subscription_index().claim("s1", KEY)

    async def failing_save(*_args: Any) -> Any:
        raise SubscriptionStoreError("disk full")

    monkeypatch.setattr(switched._subscriptions, "set_enabled", failing_save)
    with pytest.raises(SessionBackendError):
        await switched.set_subscription(
            SubscriptionsSetParams(
                session_id=switched.session_id, external_key=KEY, enabled=enabled
            )
        )

    assert (await subscription_index().owners())[KEY] == "s1"


@pytest.mark.asyncio
async def test_auto_fix_cannot_be_turned_on_in_an_archived_session(
    tmp_path: Path,
) -> None:
    adapter = _Adapter(tmp_path)
    adapter._metadata = cast(Any, SimpleNamespace(archived_at="2026-11-03"))
    params = SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)

    with pytest.raises(SessionBackendError) as live:
        await adapter.set_subscription(params)
    with pytest.raises(SessionBackendError) as stored:
        await set_stored_subscription(
            adapter._session_dir(),
            params,
            watched=[(KEY, _details())],
            auto_fixable=[KEY],
            archived=True,
        )

    assert live.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert stored.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert adapter._subscriptions.find(KEY) is None


@pytest.mark.asyncio
async def test_auto_fix_turned_off_while_archived_is_not_claimed_on_unarchive(
    tmp_path: Path,
) -> None:
    adapter = await _subscribed(tmp_path)
    await adapter.subscriptions_archive_changed(archived=True)

    await set_stored_subscription(
        adapter._session_dir(),
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=False),
        watched=[(KEY, _details())],
        auto_fixable=[KEY],
        archived=True,
    )
    await set_stored_session_archived(adapter._session_dir(), archived=False)

    assert KEY not in await subscription_index().owners()


@pytest.mark.asyncio
async def test_a_fork_starts_with_auto_fix_off(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path)
    fork = _Adapter(tmp_path, "fork")

    await fork.copy_subscriptions_from_fork("s1")
    await fork._evaluate_subscription(KEY, _snapshot())

    [copied] = fork._subscriptions.snapshot()
    assert copied.enabled is False
    assert fork.calls == []


@pytest.mark.asyncio
async def test_a_cleared_session_keeps_auto_fix_and_its_hidden_source_gives_it_up(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    source = await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")

    await replacement.carry_subscriptions_from("s1")
    await source._evaluate_subscription(KEY, _snapshot())
    await replacement._evaluate_subscription(KEY, _snapshot())

    [carried] = replacement._subscriptions.snapshot()
    assert carried.enabled is True
    assert (await subscription_index().owners())[KEY] == "cleared"
    assert "s1" not in await subscription_index().subscribed_sessions()
    assert source.calls == []
    assert [call[0] for call in replacement.calls] == ["start"]


@pytest.mark.asyncio
async def test_an_unsaved_cleared_session_delivers_for_its_source_until_saved(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")
    saved = False
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: saved)

    await replacement.carry_subscriptions_from("s1")
    owner_while_unsaved = (await subscription_index().owners())[KEY]
    listed = await replacement.list_subscriptions(cast(Any, None))
    await replacement._evaluate_subscription(KEY, _snapshot())
    saved = True
    await replacement.persist_subscriptions_after_promotion(was_ephemeral=True)

    assert owner_while_unsaved == "s1"
    assert [(item.enabled, item.state) for item in listed.subscriptions] == [
        (True, "active")
    ]
    assert [call[0] for call in replacement.calls] == ["start"]
    assert (await subscription_index().owners())[KEY] == "cleared"
    assert replacement.carried_from is None


@pytest.mark.asyncio
async def test_auto_fix_turned_off_in_an_unsaved_cleared_session_stays_off(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")
    saved = False
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: saved)
    await replacement.carry_subscriptions_from("s1")

    await replacement.set_subscription(
        SubscriptionsSetParams(
            session_id=replacement.session_id, external_key=KEY, enabled=False
        )
    )
    owners_while_unsaved = await subscription_index().owners()
    saved = True
    await replacement.persist_subscriptions_after_promotion(was_ephemeral=True)

    assert KEY not in owners_while_unsaved
    assert "s1" not in await subscription_index().subscribed_sessions()
    assert KEY not in await subscription_index().owners()


@pytest.mark.asyncio
async def test_auto_fix_turned_back_on_in_an_unsaved_cleared_session_delivers(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")
    saved = False
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: saved)
    await replacement.carry_subscriptions_from("s1")

    for enabled in (False, True):
        await replacement.set_subscription(
            SubscriptionsSetParams(
                session_id=replacement.session_id, external_key=KEY, enabled=enabled
            )
        )
    listed = await replacement.list_subscriptions(cast(Any, None))
    await replacement._evaluate_subscription(KEY, _snapshot())
    saved = True
    await replacement.persist_subscriptions_after_promotion(was_ephemeral=True)

    shown = listed.subscriptions[0]
    assert (shown.enabled, shown.pause_reason) == (True, None)
    assert [call[0] for call in replacement.calls] == ["start"]
    assert (await subscription_index().owners())[KEY] == "cleared"


@pytest.mark.asyncio
async def test_a_source_reopened_while_its_cleared_replacement_is_unsaved_stays_quiet(
    tmp_path: Path, on_branch: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")
    monkeypatch.setattr(replacement, "_persists_to_disk", lambda: False)
    await replacement.carry_subscriptions_from("s1")
    source._carried_elsewhere = lambda: replacement.carried_from == "s1"

    await source._evaluate_subscription(KEY, _snapshot())
    await replacement._evaluate_subscription(KEY, _snapshot())

    assert source.calls == []
    assert [call[0] for call in replacement.calls] == ["start"]


@pytest.mark.asyncio
async def test_a_clear_whose_copy_fails_leaves_the_source_its_pull_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _subscribed(tmp_path)
    replacement = _Adapter(tmp_path, "cleared")

    async def failing_copy(*_args: Any) -> None:
        raise SubscriptionStoreError("disk full")

    monkeypatch.setattr(replacement._subscriptions, "carry_over", failing_copy)
    with pytest.raises(SessionBackendError):
        await replacement.carry_subscriptions_from("s1")

    assert (await subscription_index().owners())[KEY] == "s1"
    assert "s1" in await subscription_index().subscribed_sessions()


@pytest.mark.asyncio
async def test_a_cleared_session_does_not_take_a_pr_its_source_did_not_own(
    tmp_path: Path,
) -> None:
    await _subscribed(tmp_path, "s1")
    await _subscribed(tmp_path, "s2")
    replacement = _Adapter(tmp_path, "cleared")

    await replacement.carry_subscriptions_from("s1")

    [carried] = replacement._subscriptions.snapshot()
    assert carried.enabled is False
    assert (await subscription_index().owners())[KEY] == "s2"


@pytest.mark.asyncio
async def test_turning_auto_fix_on_elsewhere_supersedes_the_first_session(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    first = await _subscribed(tmp_path, "s1")
    second = await _subscribed(tmp_path, "s2")

    await first._evaluate_subscription(KEY, _snapshot())
    await second._evaluate_subscription(KEY, _snapshot())
    listed = await first.list_subscriptions(cast(Any, None))

    assert first.calls == []
    assert [call[0] for call in second.calls] == ["start"]
    shown = listed.subscriptions[0]
    assert (shown.enabled, shown.pause_reason) == (False, "superseded")
    # The first session's own file is left as it was.
    [stored] = read_stored_subscriptions(first._session_dir() / "subscriptions.json")
    assert (stored.state, stored.pause_reason) == ("active", None)
    assert await subscription_index().subscribed_sessions() == {"s2": frozenset({KEY})}


@pytest.mark.asyncio
async def test_when_the_owner_turns_auto_fix_off_nobody_takes_the_pull_request_back(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    first = await _subscribed(tmp_path, "s1")
    second = await _subscribed(tmp_path, "s2")
    await second.set_subscription(
        SubscriptionsSetParams(session_id="s2", external_key=KEY, enabled=False)
    )

    await first._evaluate_subscription(KEY, _snapshot())
    before_restart = first.calls.copy()
    stored_sessions = sorted((tmp_path / "unified").iterdir())
    await subscription_index().rebuild(stored_sessions, scanned=list(stored_sessions))
    restarted = _Adapter(tmp_path, "s1")
    await restarted.restore_subscriptions()
    await restarted._evaluate_subscription(KEY, _snapshot())
    pending = await pending_events(restarted._session_dir(), KEY, _snapshot())
    listed = await restarted.list_subscriptions(cast(Any, None))

    assert before_restart == []
    assert restarted.calls == []
    assert pending == frozenset()
    shown = listed.subscriptions[0]
    assert (shown.enabled, shown.pause_reason) == (False, "superseded")
    assert await subscription_index().owners() == {}


@pytest.mark.asyncio
async def test_auto_fix_needs_the_flag_and_a_known_pull_request(tmp_path: Path) -> None:
    adapter = _Adapter(tmp_path)

    with pytest.raises(SessionBackendError) as unknown:
        await adapter.set_subscription(
            SubscriptionsSetParams(
                session_id="s1", external_key="github.com/o/r/pull/9", enabled=True
            )
        )
    adapter.enabled = False
    with pytest.raises(SessionBackendError) as unavailable:
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        )
    listed = await adapter.list_subscriptions(cast(Any, None))

    assert unknown.value.code is ProtocolErrorCode.INVALID_PARAMS
    assert unavailable.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert listed.available is False


@pytest.mark.asyncio
async def test_auto_fix_is_off_until_its_experimental_setting_is_on(
    tmp_path: Path,
) -> None:
    adapter = _Adapter(tmp_path)
    adapter.auto_fix = False

    with pytest.raises(SessionBackendError) as unavailable:
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        )
    listed = await adapter.list_subscriptions(cast(Any, None))

    assert unavailable.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert listed.available is False


@pytest.mark.asyncio
async def test_auto_fix_is_off_on_the_target_runtime(tmp_path: Path) -> None:
    adapter = _Adapter(tmp_path)
    adapter.local_runtime = False

    listed = await adapter.list_subscriptions(cast(Any, None))

    assert listed.available is False


@pytest.mark.asyncio
async def test_auto_fix_is_for_vibe_desktop_only(tmp_path: Path) -> None:
    adapter = _Adapter(tmp_path)
    adapter.desktop = False

    with pytest.raises(SessionBackendError) as unavailable:
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        )
    listed = await adapter.list_subscriptions(cast(Any, None))

    assert unavailable.value.code is ProtocolErrorCode.INVALID_REQUEST
    assert listed.available is False


@pytest.mark.parametrize(
    ("branch", "dirty", "push_url", "expected"),
    [
        pytest.param("fix/login", False, None, True, id="on-branch"),
        pytest.param("main", False, None, False, id="other-branch"),
        pytest.param("fix/login", True, None, False, id="dirty"),
        pytest.param(
            "fix/login",
            False,
            "https://github.com/someone/r.git",
            False,
            id="pushes-to-a-fork",
        ),
        pytest.param(
            "fix/login", False, "git@github-work:o/r.git", True, id="ssh-host-alias"
        ),
        pytest.param(
            "fix/login",
            False,
            "ssh://git@ssh.github.com:443/o/r.git",
            True,
            id="ssh-over-https-port",
        ),
        pytest.param(
            "fix/login", False, "git@gitlab.example:o/r.git", False, id="gitlab-host"
        ),
        pytest.param(
            "fix/login",
            False,
            "https://git.example/o/sub/r.git",
            False,
            id="gitlab-subgroup",
        ),
        pytest.param(
            "fix/login", False, "git@bitbucket.org:o/r.git", False, id="bitbucket"
        ),
    ],
)
def test_the_checkout_guard_reads_the_branch_the_worktree_and_the_push_remote(
    tmp_path: Path, branch: str, dirty: bool, push_url: str | None, expected: bool
) -> None:
    repo = Repo.init(tmp_path, initial_branch=branch)
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    repo.create_remote("origin", "https://github.com/o/r.git")
    if push_url is not None:
        repo.create_remote("fork", push_url)
        repo.config_writer().set_value("remote", "pushDefault", "fork").release()
    (tmp_path / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    if dirty:
        (tmp_path / "file.txt").write_text("changed\n")

    assert (
        subscriptions_module._checkout_matches(
            str(tmp_path), _snapshot(), cast(Any, None)
        )
        is expected
    )


@pytest.mark.asyncio
async def test_a_fork_pull_request_on_a_branch_of_the_same_name_cannot_be_auto_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _Adapter(tmp_path, "s1")
    adapter.reads_the_pull_request_cache = True
    fork = replace(_snapshot(), source_repository="someone/r")
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda key: SimpleNamespace(snapshot=fork) if key == KEY else None
        ),
    )

    listed = await adapter.list_subscriptions(cast(Any, None))
    with pytest.raises(SessionBackendError) as refused:
        await adapter.set_subscription(
            SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=True)
        )

    assert KEY not in listed.auto_fixable
    assert refused.value.code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_a_pull_request_not_read_yet_is_not_offered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _Adapter(tmp_path, "s1")
    adapter.reads_the_pull_request_cache = True
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(get=lambda _key: None),
    )

    listed = await adapter.list_subscriptions(cast(Any, None))

    assert listed.auto_fixable == []


@pytest.mark.asyncio
async def test_a_pull_request_read_without_its_head_repository_is_not_offered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _Adapter(tmp_path, "s1")
    adapter.reads_the_pull_request_cache = True
    unknown = replace(_snapshot(), source_repository=None)
    monkeypatch.setattr(
        subscriptions_module,
        "pull_request_cache",
        lambda: SimpleNamespace(
            get=lambda key: SimpleNamespace(snapshot=unknown) if key == KEY else None
        ),
    )

    listed = await adapter.list_subscriptions(cast(Any, None))

    assert KEY not in listed.auto_fixable


def test_the_client_projection_reduces_subscriptions_updated() -> None:
    projection = ClientProjection(
        PublicSessionState(
            event_id=0,
            session=PublicSession(
                id="s1", status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
            history=[],
            turns=[],
            active_callbacks=[],
        )
    )
    params = SubscriptionsUpdatedParams(
        event_id=1,
        session_id="s1",
        emitted_at=1,
        available=True,
        subscriptions=[
            PublicSubscription(external_key=KEY, enabled=True, state="active")
        ],
    )

    event = projection.consume(
        Notification(
            method="subscriptions/updated",
            params=params.model_dump(mode="json", by_alias=True),
        )
    )

    assert isinstance(event, SubscriptionsUpdated)
    assert event.available is True
    assert event.subscriptions[0].external_key == KEY
    assert projection.last_event_id == 1


def _read(session_id: str, snapshot: PullRequestSnapshot, key: str = KEY) -> Read:
    return Read(
        session_id=session_id,
        entry=CachedPullRequest(
            external_key=key, snapshot=snapshot, read_at="T", full_read_at="T"
        ),
        changed=False,
        local=True,
    )


@pytest.mark.asyncio
async def test_a_stored_session_its_project_opts_out_of_is_not_watched(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")
    unwatched: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, _params: None,
        loaded=lambda _session_id: False,
        clock=lambda: 0.0,
    )

    await attention.scan(
        str(tmp_path), lambda _session_id: asyncio.sleep(0, False), unwatched.append
    )

    assert attention._sessions == {}
    assert unwatched == ["s1"]


@pytest.mark.asyncio
async def test_a_stored_session_with_new_events_asks_for_attention_once(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")
    asked: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, params: asked.append(params.session_id),
        loaded=lambda _session_id: False,
        clock=lambda: 0.0,
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )

    for snapshot in (_snapshot(), _snapshot(), _snapshot(failing=("lint", "test"))):
        attention.read(_read("s1", snapshot))
        for task in list(attention._tasks):
            await task

    assert asked == ["s1", "s1"]


@pytest.mark.asyncio
async def test_attention_for_the_same_events_backs_off(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")
    asked: list[float] = []
    now = [0.0]
    attention = SubscriptionAttention(
        lambda _method, _params: asked.append(now[0]),
        loaded=lambda _session_id: False,
        clock=lambda: now[0],
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )

    for minute in range(0, 120, 5):
        now[0] = minute * 60.0
        attention.read(_read("s1", _snapshot()))
        for task in list(attention._tasks):
            await task

    assert [at / 60 for at in asked] == [0, 5, 15, 35, 75]


@pytest.mark.asyncio
async def test_attention_keeps_backing_off_while_a_session_loads_and_is_released(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")
    asked: list[float] = []
    now = [0.0]
    loaded = [False]
    attention = SubscriptionAttention(
        lambda _method, _params: asked.append(now[0]),
        loaded=lambda _session_id: loaded[0],
        clock=lambda: now[0],
    )

    async def scan() -> None:
        await attention.scan(
            str(tmp_path),
            lambda _session_id: asyncio.sleep(0, True),
            lambda _session_id: None,
        )

    async def read_at(minute: int) -> None:
        now[0] = minute * 60.0
        attention.read(_read("s1", _snapshot()))
        for task in list(attention._tasks):
            await task

    await scan()
    await read_at(0)
    loaded[0] = True
    await scan()
    loaded[0] = False
    await scan()
    await read_at(6)

    assert asked == [0.0, 360.0]
    await read_at(12)
    assert asked == [0.0, 360.0]


async def _attention_asked(
    tmp_path: Path, session_id: str, *, loaded: bool
) -> list[str]:
    asked: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, params: asked.append(params.session_id),
        loaded=lambda _session_id: loaded,
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )
    attention.read(_read(session_id, _snapshot()))
    for task in list(attention._tasks):
        await task
    return asked


@pytest.mark.asyncio
async def test_attention_backs_off_per_pull_request(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path, "s1")
    adapter._artifact_service = cast(
        Any, SimpleNamespace(watched=lambda: [(KEY, _details()), (KEY2, _details(2))])
    )
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY2, enabled=True)
    )
    asked: list[float] = []
    now = [0.0]
    attention = SubscriptionAttention(
        lambda _method, _params: asked.append(now[0]),
        loaded=lambda _session_id: False,
        clock=lambda: now[0],
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )

    for at, key, failing in (
        (0.0, KEY, "lint"),
        (0.0, KEY2, "test"),
        (60.0, KEY, "lint"),
    ):
        now[0] = at
        attention.read(_read("s1", _snapshot(failing=(failing,)), key))
        for task in list(attention._tasks):
            await task

    assert asked == [0.0, 0.0]


@pytest.mark.asyncio
async def test_a_session_that_leaves_the_index_is_unwatched(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path, "s1")
    unwatched: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, _params: None, loaded=lambda _session_id: False
    )
    await attention.scan(
        str(tmp_path), lambda _session_id: asyncio.sleep(0, True), unwatched.append
    )
    after_first_scan = unwatched.copy()
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=False)
    )

    await attention.scan(
        str(tmp_path), lambda _session_id: asyncio.sleep(0, True), unwatched.append
    )

    assert after_first_scan == []
    assert unwatched == ["s1"]


@pytest.mark.asyncio
async def test_attention_skips_a_loaded_session(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    await _subscribed(tmp_path, "s1")

    assert await _attention_asked(tmp_path, "s1", loaded=True) == []
    assert await _attention_asked(tmp_path, "s1", loaded=False) == ["s1"]


@pytest.mark.asyncio
async def test_attention_skips_a_session_that_switched_auto_fix_off(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path, "s1")
    await adapter.set_subscription(
        SubscriptionsSetParams(session_id="s1", external_key=KEY, enabled=False)
    )

    assert await _attention_asked(tmp_path, "s1", loaded=False) == []


@pytest.mark.asyncio
async def test_pending_events_leave_out_handled_and_untrusted_events(
    tmp_path: Path, on_branch: dict[str, bool]
) -> None:
    adapter = await _subscribed(tmp_path, "s1")
    await adapter._evaluate_subscription(KEY, _snapshot())

    pending = await pending_events(
        adapter._session_dir(),
        KEY,
        _snapshot(
            conflicting=True, comments=(_comment(1, "NONE"), _comment(2, "MEMBER"))
        ),
    )

    assert pending == {"conflicting:abc123", "review_comment:2"}


def _logging_config(*, enabled: bool) -> Any:
    return SimpleNamespace(session_logging=SimpleNamespace(enabled=enabled))


async def _watch_subscribed(host: SimpleNamespace, attention: object) -> None:
    host._scan_subscribed_sessions = partial(
        UnifiedHarnessBackendHostAdapter._scan_subscribed_sessions, cast(Any, host)
    )
    await UnifiedHarnessBackendHostAdapter._watch_subscribed_sessions(
        cast(Any, host), cast(Any, attention)
    )


@pytest.mark.asyncio
async def test_the_watch_waits_for_a_desktop_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_rebuild(_storage_root: str) -> None:
        return None

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    available = iter([False, True])
    calls: list[str] = []

    class _Attention:
        def stop_watching(self, _unwatch: object) -> None:
            calls.append("stop")

        async def scan(
            self, _storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            calls.append("scan")
            raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: next(available),
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=no_rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert calls == ["stop", "scan"]


@pytest.mark.asyncio
async def test_a_failed_scan_does_not_end_the_watch_of_subscribed_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_rebuild(_storage_root: str) -> None:
        return None

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    scans: list[str] = []

    class _Attention:
        async def scan(
            self, storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            scans.append(storage_root)
            if len(scans) == 1:
                raise OSError("index unreadable")
            if len(scans) == 3:
                raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=no_rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert scans == ["/store"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("runtime", "available"), [("local", True), ("target", False)])
async def test_an_unloaded_session_offers_auto_fix_only_on_the_local_runtime(
    tmp_path: Path, runtime: str, available: bool
) -> None:
    session_dir = tmp_path / "unified" / "s1"
    session_dir.mkdir(parents=True)
    (session_dir / "meta.json").write_text(json.dumps({"runtime": runtime}))
    host = SimpleNamespace(_auto_fix_available=lambda context: True)

    offered = await UnifiedHarnessBackendHostAdapter._stored_auto_fix_available(
        cast(Any, host), cast(Any, SimpleNamespace(storage_root=str(tmp_path))), "s1"
    )

    assert offered is available


@pytest.mark.asyncio
async def test_a_throwaway_storage_root_leaves_the_index_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rebuilds: list[str] = []

    async def rebuild(storage_root: str) -> None:
        rebuilds.append(storage_root)

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/tmp/x", config=_logging_config(enabled=False)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=rebuild),
    )

    await _watch_subscribed(host, None)

    assert rebuilds == []


@pytest.mark.asyncio
async def test_a_failed_first_index_rebuild_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rebuilds: list[str] = []

    async def rebuild(storage_root: str) -> None:
        rebuilds.append(storage_root)
        if len(rebuilds) == 1:
            raise OSError("index locked")

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    scans: list[str] = []

    class _Attention:
        async def scan(
            self, storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            scans.append(storage_root)
            raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert rebuilds == ["/store", "/store"]
    assert scans == ["/store"]


def test_the_scan_lists_every_session_and_the_unarchived_subscribed_ones(
    tmp_path: Path,
) -> None:
    unified = tmp_path / "unified"
    for name in ("plain", "subscribed", "archived"):
        (unified / name).mkdir(parents=True)
    (unified / "subscribed" / "subscriptions.json").write_text("{}")
    (unified / "archived" / "subscriptions.json").write_text("{}")
    (unified / "archived" / "meta.json").write_text(
        json.dumps({
            "session_id": "archived",
            "start_time": "2026-11-03T10:00:00+00:00",
            "end_time": None,
            "git_commit": None,
            "git_branch": None,
            "environment": {},
            "username": "dev",
            "archived_at": "2026-11-03T11:00:00+00:00",
        })
    )

    found = scan_sessions(str(tmp_path))

    assert sorted(Path(folder).name for folder in found["scanned"]) == [
        "archived",
        "plain",
        "subscribed",
    ]
    assert found["subscribed"] == [str(unified / "subscribed")]


@pytest.mark.asyncio
async def test_the_index_is_rebuilt_once_per_storage_root(tmp_path: Path) -> None:
    runs: list[str] = []

    class _Worker:
        def add_jobs(self, _job_set: str) -> None:
            pass

        async def run(self, job: str, args: dict[str, str]) -> dict[str, list[str]]:
            runs.append(job)
            return scan_sessions(args["storage_root"])

    rebuild = SubscriptionIndexRebuild(cast(Any, _Worker()))

    await rebuild.rebuild_once(str(tmp_path))
    await rebuild.rebuild_once(str(tmp_path))

    assert runs == ["subscriptions.scan"]
