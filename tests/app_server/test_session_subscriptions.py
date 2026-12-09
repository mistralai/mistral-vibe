from __future__ import annotations

import json
import os
from pathlib import Path
import stat

import pytest

from vibe.app_server import _session_subscriptions as subscriptions_module
from vibe.app_server._session_subscriptions import (
    MAX_LEDGER_ENTRIES,
    SessionSubscriptions,
    SubscriptionStoreError,
    read_stored_subscriptions,
)
from vibe.core.subscriptions import Subscription


def _subscription(subscription_id: str = "sub", number: int = 1) -> Subscription:
    return Subscription(
        id=subscription_id,
        source="github_pull_request",
        routing_key=f"github:v1:repo:o/r:pull_request:{number}",
        external_key=f"github.com/o/r/pull/{number}",
    )


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
async def test_the_store_file_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "session" / "subscriptions.json"
    store = SessionSubscriptions(path, persistent=lambda: True)

    await store.upsert(_subscription())

    assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(path.parent.stat().st_mode) & 0o077 == 0


@pytest.mark.asyncio
async def test_subscriptions_persist_and_restore(tmp_path: Path) -> None:
    path = tmp_path / "subscriptions.json"
    store = SessionSubscriptions(path, persistent=lambda: True)
    await store.upsert(_subscription())
    recorded = await store.record("sub", "conflicting:abc", "delivered", now=100.0)

    restored = SessionSubscriptions(path, persistent=lambda: True)
    await restored.restore()

    assert recorded is not None
    assert restored.snapshot() == [recorded]
    assert read_stored_subscriptions(path) == [recorded]
    assert json.loads(path.read_text(encoding="utf-8"))["format"] == (
        "vibe.subscriptions/v1"
    )


@pytest.mark.asyncio
async def test_upsert_replaces_a_subscription_by_id(tmp_path: Path) -> None:
    store = SessionSubscriptions(
        tmp_path / "subscriptions.json", persistent=lambda: False
    )
    await store.upsert(_subscription("a", 1))
    await store.upsert(_subscription("b", 2))

    await store.upsert(_subscription("a", 1).model_copy(update={"state": "paused"}))

    assert [(item.id, item.state) for item in store.snapshot()] == [
        ("a", "paused"),
        ("b", "active"),
    ]


@pytest.mark.asyncio
async def test_a_skipped_event_is_recorded_as_skipped(tmp_path: Path) -> None:
    store = SessionSubscriptions(
        tmp_path / "subscriptions.json", persistent=lambda: False
    )
    await store.upsert(_subscription())

    recorded = await store.record("sub", "review_comment:1", "skipped_untrusted")

    assert recorded is not None
    assert recorded.ledger["review_comment:1"].outcome == "skipped_untrusted"
    assert await store.record("missing", "review_comment:1", "delivered") is None


@pytest.mark.asyncio
async def test_without_a_read_the_ledger_keeps_the_newest_entries(
    tmp_path: Path,
) -> None:
    store = SessionSubscriptions(
        tmp_path / "subscriptions.json", persistent=lambda: False
    )
    await store.upsert(_subscription())

    for index in range(MAX_LEDGER_ENTRIES + 2):
        await store.record("sub", f"key:{index}", "skipped_untrusted", now=index)

    [subscription] = store.snapshot()
    assert len(subscription.ledger) == MAX_LEDGER_ENTRIES
    assert "key:0" not in subscription.ledger
    assert "key:1" not in subscription.ledger
    assert f"key:{MAX_LEDGER_ENTRIES + 1}" in subscription.ledger


@pytest.mark.asyncio
async def test_a_long_lived_pull_request_keeps_its_open_problems(
    tmp_path: Path,
) -> None:
    store = SessionSubscriptions(
        tmp_path / "subscriptions.json", persistent=lambda: False
    )
    await store.upsert(_subscription())
    # An old review comment that is still open, then many pushes that each
    # fail a check.
    await store.record("sub", "review_comment:1", "delivered", now=0.0)
    for push in range(MAX_LEDGER_ENTRIES + 10):
        head = f"sha{push}"
        await store.record(
            "sub",
            f"check_failed:{head}:lint",
            "delivered",
            live=lambda key, head=head: (
                key == "review_comment:1" or key.startswith(f"check_failed:{head}:")
            ),
            now=float(push + 1),
        )

    [subscription] = store.snapshot()
    assert set(subscription.ledger) == {
        "review_comment:1",
        f"check_failed:sha{MAX_LEDGER_ENTRIES + 9}:lint",
    }


@pytest.mark.asyncio
async def test_the_size_cap_never_drops_a_live_key(tmp_path: Path) -> None:
    store = SessionSubscriptions(
        tmp_path / "subscriptions.json", persistent=lambda: False
    )
    await store.upsert(_subscription())
    for index in range(MAX_LEDGER_ENTRIES + 5):
        await store.record(
            "sub",
            f"review_comment:{index}",
            "skipped_untrusted",
            live=lambda _key: True,
            now=float(index),
        )

    [subscription] = store.snapshot()
    assert len(subscription.ledger) == MAX_LEDGER_ENTRIES + 5


@pytest.mark.asyncio
async def test_fields_a_newer_build_added_are_ignored_not_read_as_corrupt(
    tmp_path: Path,
) -> None:
    path = tmp_path / "subscriptions.json"
    stored = _subscription().model_dump(mode="json")
    stored["ledger"] = {
        "conflicting:abc": {"outcome": "delivered", "at": 1.0, "by": "x"}
    }
    path.write_text(
        json.dumps({
            "format": "vibe.subscriptions/v1",
            "subscriptions": [{**stored, "added_later": True}],
            "also_added_later": 1,
        }),
        encoding="utf-8",
    )
    store = SessionSubscriptions(path, persistent=lambda: True)

    await store.restore()

    [restored] = store.snapshot()
    assert restored.external_key == "github.com/o/r/pull/1"
    assert list(restored.ledger) == ["conflicting:abc"]


@pytest.mark.asyncio
async def test_a_corrupt_store_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "subscriptions.json"
    path.write_text("not-json", encoding="utf-8")
    store = SessionSubscriptions(path, persistent=lambda: True)

    with pytest.raises(SubscriptionStoreError) as exc_info:
        await store.restore()
    await store.persist()

    assert str(path) in str(exc_info.value)
    assert path.read_text(encoding="utf-8") == "not-json"
    assert read_stored_subscriptions(path) == []


@pytest.mark.asyncio
async def test_a_corrupt_store_is_quarantined(tmp_path: Path) -> None:
    path = tmp_path / "subscriptions.json"
    path.write_text("not-json", encoding="utf-8")
    store = SessionSubscriptions(path, persistent=lambda: True)
    with pytest.raises(SubscriptionStoreError):
        await store.restore()

    quarantine_path = await store.quarantine_corrupt_store()
    await store.persist()

    assert not path.samefile(quarantine_path)
    assert quarantine_path.read_text(encoding="utf-8") == "not-json"
    assert store.snapshot() == []
    assert json.loads(path.read_text(encoding="utf-8"))["subscriptions"] == []


@pytest.mark.asyncio
async def test_mutations_are_atomic_when_persistence_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "subscriptions.json"
    store = SessionSubscriptions(path, persistent=lambda: True)
    await store.upsert(_subscription())
    before = store.snapshot()
    persisted = path.read_text(encoding="utf-8")

    async def fail_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(subscriptions_module, "atomic_replace", fail_write)

    with pytest.raises(SubscriptionStoreError):
        await store.upsert(_subscription("other", 2))
    assert store.snapshot() == before

    with pytest.raises(SubscriptionStoreError):
        await store.record("sub", "conflicting:abc", "delivered")
    assert store.snapshot() == before

    with pytest.raises(SubscriptionStoreError):
        await store.replace([])
    assert store.snapshot() == before
    assert path.read_text(encoding="utf-8") == persisted


@pytest.mark.asyncio
async def test_a_fork_starts_with_its_parents_subscriptions_disabled(
    tmp_path: Path,
) -> None:
    parent_path = tmp_path / "parent" / "subscriptions.json"
    parent = SessionSubscriptions(parent_path, persistent=lambda: True)
    await parent.upsert(
        _subscription().model_copy(
            update={"enabled_by": "default", "default_pending": True}
        )
    )
    await parent.record("sub", "conflicting:abc", "delivered", now=1.0)
    fork = SessionSubscriptions(
        tmp_path / "fork" / "subscriptions.json", persistent=lambda: True
    )

    await fork.copy_from_fork(parent_path)

    [copied] = fork.snapshot()
    assert copied.enabled is False
    assert (copied.enabled_by, copied.default_pending) == (None, False)
    assert "conflicting:abc" in copied.ledger
    assert [item.enabled for item in parent.snapshot()] == [True]


@pytest.mark.asyncio
async def test_turning_a_subscription_on_resumes_it(tmp_path: Path) -> None:
    store = SessionSubscriptions(
        tmp_path / "subscriptions.json", persistent=lambda: True
    )
    await store.upsert(_subscription())
    await store.pause("sub", "checkout_mismatch")

    off = await store.set_enabled("sub", False, by="user")
    on = await store.set_enabled("sub", True, by="agent")

    assert off is not None
    assert (off.enabled, off.state, off.pause_reason) == (
        False,
        "paused",
        "checkout_mismatch",
    )
    assert on is not None
    assert (on.enabled, on.state, on.pause_reason) == (True, "active", None)
    assert (off.enabled_by, on.enabled_by) == ("user", "agent")
    assert store.find("github.com/o/r/pull/1") == on
    assert store.find("github.com/o/r/pull/2") is None
    assert await store.pause("missing", "superseded") is None


@pytest.mark.asyncio
async def test_a_fork_does_not_inherit_its_parents_pause(tmp_path: Path) -> None:
    parent_path = tmp_path / "parent" / "subscriptions.json"
    parent = SessionSubscriptions(parent_path, persistent=lambda: True)
    await parent.upsert(
        _subscription("paused", 1).model_copy(
            update={"state": "paused", "pause_reason": "budget_exhausted"}
        )
    )
    await parent.upsert(_subscription("ended", 2).model_copy(update={"state": "ended"}))
    fork = SessionSubscriptions(
        tmp_path / "fork" / "subscriptions.json", persistent=lambda: True
    )

    await fork.copy_from_fork(parent_path)

    copied = {item.id: item for item in fork.snapshot()}
    assert copied["paused"].state == "active"
    assert copied["paused"].pause_reason is None
    assert copied["ended"].state == "ended"
    assert [item.state for item in parent.snapshot()] == ["paused", "ended"]


async def _checked_store(path: Path) -> SessionSubscriptions:
    store = SessionSubscriptions(path, persistent=lambda: True)
    await store.upsert(_subscription("a", 1))
    await store.upsert(_subscription("b", 2))
    await store.set_archive_on_merge("a", True)
    await store.set_archive_on_merge("b", True)
    await store.record_pull_request_state("a", "merged")
    return store


@pytest.mark.asyncio
async def test_checking_a_checked_pr_again_keeps_its_recorded_merge(
    tmp_path: Path,
) -> None:
    store = await _checked_store(tmp_path / "subscriptions.json")

    await store.set_archive_on_merge("a", True)
    await store.set_archive_on_merge("b", False)

    [a, b] = store.snapshot()
    assert a.archive_on_merge is not None
    assert a.archive_on_merge.pull_request_state == "merged"
    assert b.archive_on_merge is None


@pytest.mark.asyncio
async def test_clearing_archive_on_merge_unchecks_every_pr(tmp_path: Path) -> None:
    store = await _checked_store(tmp_path / "subscriptions.json")

    await store.clear_archive_on_merge()

    assert [item.archive_on_merge for item in store.snapshot()] == [None, None]


@pytest.mark.asyncio
async def test_a_fork_drops_archive_on_merge_and_a_clear_keeps_it(
    tmp_path: Path,
) -> None:
    parent_path = tmp_path / "parent" / "subscriptions.json"
    await _checked_store(parent_path)
    fork = SessionSubscriptions(
        tmp_path / "fork" / "subscriptions.json", persistent=lambda: True
    )
    cleared = SessionSubscriptions(
        tmp_path / "cleared" / "subscriptions.json", persistent=lambda: True
    )

    await fork.copy_from_fork(parent_path)
    await cleared.carry_over(parent_path, lambda _key: False)

    assert [item.archive_on_merge for item in fork.snapshot()] == [None, None]
    assert all(item.archive_on_merge is not None for item in cleared.snapshot())


@pytest.mark.asyncio
async def test_a_clear_asks_again_for_a_checkout_its_source_asked_for(
    tmp_path: Path,
) -> None:
    parent_path = tmp_path / "parent" / "subscriptions.json"
    parent = SessionSubscriptions(parent_path, persistent=lambda: True)
    await parent.upsert(_subscription())
    [subscription] = parent.snapshot()
    await parent.pause(subscription.id, "checkout_mismatch", checkout_asked=True)
    cleared = SessionSubscriptions(
        tmp_path / "cleared" / "subscriptions.json", persistent=lambda: True
    )

    await cleared.carry_over(parent_path, lambda _key: True)

    [carried] = cleared.snapshot()
    assert (carried.pause_reason, carried.checkout_asked) == (
        "checkout_mismatch",
        False,
    )


@pytest.mark.asyncio
async def test_a_subscription_without_archive_on_merge_stores_no_field(
    tmp_path: Path,
) -> None:
    path = tmp_path / "subscriptions.json"
    store = SessionSubscriptions(path, persistent=lambda: True)

    await store.upsert(_subscription())

    assert "archive_on_merge" not in path.read_text()
