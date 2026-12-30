from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import stat

import pytest

from vibe.app_server import _unified_scheduled_loops as scheduled_loops_module
from vibe.app_server._loop_schedule import ScheduledLoopSchedule
from vibe.app_server._unified_scheduled_loops import (
    ScheduledLoopStoreError,
    ScheduledPrompt,
    UnifiedScheduledLoops,
    load_stored_loops,
    read_stored_loops,
    stored_loops_path,
)
from vibe.core.loop import LoopError


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
async def test_scheduled_loops_store_file_is_owner_only(tmp_path: Path) -> None:
    """*Prepare*: A persistent Unified loop store with no file yet.
    *Do*: Create one scheduled loop, which persists the store.
    *Assert*: The store file is created owner-only.
    """
    # Prepare
    path = tmp_path / "scheduled-loops.json"
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)

    # Do
    await loops.create("30s", "check the build")

    # Assert
    assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


@pytest.mark.asyncio
async def test_scheduled_loops_persist_reschedule_and_restore(tmp_path: Path) -> None:
    """*Prepare*: A persistent Unified loop store with one scheduled prompt.
    *Do*: Mark the loop fired and restore the store from disk.
    *Assert*: The restored loop keeps its identity and rescheduled fire time.
    """
    # Prepare
    path = tmp_path / "scheduled-loops.json"
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)
    created = await loops.create("30s", "check the build")

    # Do
    rescheduled = await loops.mark_fired(created.id, now=100.0)
    restored = UnifiedScheduledLoops(path, persistent=lambda: True)
    await restored.restore()

    # Assert
    assert rescheduled is not None
    assert rescheduled.next_fire_at == 130.0
    assert await restored.list() == [rescheduled]
    assert json.loads(path.read_text(encoding="utf-8"))["format"] == (
        "vibe.scheduled-loops/v1"
    )


@pytest.mark.asyncio
async def test_scheduled_loops_select_the_oldest_due_loop(tmp_path: Path) -> None:
    """*Prepare*: Two loops whose first and second fire times are both in the past.
    *Do*: Ask the store for the next due loop and reschedule it.
    *Assert*: The oldest loop fires first and moves one interval past the supplied time.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    first = await loops.create("30s", "first")
    second = await loops.create("1m", "second")
    await loops.replace([
        first.model_copy(update={"next_fire_at": 10.0}),
        second.model_copy(update={"next_fire_at": 20.0}),
    ])

    # Do
    due = await loops.due(now=30.0)
    rescheduled = await loops.mark_fired(first.id, now=30.0)

    # Assert
    assert due is not None
    assert due.id == first.id
    assert rescheduled is not None
    assert rescheduled.next_fire_at == 60.0
    assert await loops.next_due_in(now=30.0) == 0.0
    next_due = await loops.due(now=30.0)
    assert next_due is not None
    assert next_due.id == second.id


@pytest.mark.asyncio
async def test_scheduled_loops_report_a_corrupt_store(tmp_path: Path) -> None:
    """*Prepare*: A scheduled-loop file that is not valid JSON.
    *Do*: Restore it through the Unified loop store.
    *Assert*: Corruption is reported with the affected path and is not ignored.
    """
    # Prepare
    path = tmp_path / "scheduled-loops.json"
    path.write_text("not-json", encoding="utf-8")
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)

    # Do
    with pytest.raises(ScheduledLoopStoreError) as exc_info:
        await loops.restore()
    await loops.persist()

    # Assert
    assert str(path) in str(exc_info.value)
    assert path.read_text(encoding="utf-8") == "not-json"


@pytest.mark.asyncio
async def test_scheduled_loops_quarantine_a_corrupt_store(tmp_path: Path) -> None:
    """*Prepare*: A loop store whose current file is corrupt.
    *Do*: Quarantine it after restore reports the corruption.
    *Assert*: The invalid bytes survive and a new empty store can be persisted.
    """
    # Prepare
    path = tmp_path / "scheduled-loops.json"
    path.write_text("not-json", encoding="utf-8")
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)
    with pytest.raises(ScheduledLoopStoreError):
        await loops.restore()

    # Do
    quarantine_path = await loops.quarantine_corrupt_store()
    await loops.persist()

    # Assert
    assert not path.samefile(quarantine_path)
    assert quarantine_path.read_text(encoding="utf-8") == "not-json"
    assert await loops.list() == []
    assert json.loads(path.read_text(encoding="utf-8"))["loops"] == []


@pytest.mark.asyncio
async def test_scheduled_loop_mutations_are_atomic_when_persistence_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: One persisted loop and a store whose writes now fail.
    *Do*: Try every schedule mutation.
    *Assert*: Each reports failure without changing the live schedule.
    """
    # Prepare
    path = tmp_path / "scheduled-loops.json"
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)
    created = await loops.create("30s", "keep me")
    before = await loops.list()
    persisted = path.read_text(encoding="utf-8")

    async def fail_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(scheduled_loops_module, "atomic_replace", fail_write)

    # Do / Assert
    with pytest.raises(ScheduledLoopStoreError):
        await loops.create("1m", "do not retain me")
    assert await loops.list() == before

    with pytest.raises(ScheduledLoopStoreError):
        await loops.update(created.id, "do not keep me", interval="1m")
    assert await loops.list() == before

    with pytest.raises(ScheduledLoopStoreError):
        await loops.run_now(created.id)
    assert await loops.list() == before

    with pytest.raises(ScheduledLoopStoreError):
        await loops.delete(created.id)
    assert await loops.list() == before

    with pytest.raises(ScheduledLoopStoreError):
        await loops.clear()
    assert await loops.list() == before

    with pytest.raises(ScheduledLoopStoreError):
        await loops.mark_fired(created.id, now=100.0)
    assert await loops.list() == before
    assert path.read_text(encoding="utf-8") == persisted


@pytest.mark.asyncio
async def test_clearing_an_unused_schedule_does_not_create_a_store(
    tmp_path: Path,
) -> None:
    path = tmp_path / "scheduled-loops.json"
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)

    assert await loops.clear() == 0
    assert not path.exists()


@pytest.mark.asyncio
async def test_updating_a_loop_prompt_keeps_its_identity_and_next_run(
    tmp_path: Path,
) -> None:
    """*Prepare*: A persistent store with one loop due at a known time.
    *Do*: Update its prompt with the same interval, then restore the store.
    *Assert*: The loop keeps its id, creation time and next run, with the new prompt.
    """
    # Prepare
    path = tmp_path / "scheduled-loops.json"
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)
    created = await loops.create("10m", "Old\ncheck the build")
    await loops.replace([created.model_copy(update={"next_fire_at": 1234.0})])

    # Do
    updated = await loops.update(created.id, "New\ncheck the tests", interval="10M")
    restored = UnifiedScheduledLoops(path, persistent=lambda: True)
    await restored.restore()

    # Assert
    assert updated.model_dump() == {
        **created.model_dump(),
        "prompt": "New\ncheck the tests",
        "next_fire_at": 1234.0,
    }
    assert await restored.list() == [updated]


@pytest.mark.asyncio
async def test_a_cron_respaced_on_edit_keeps_its_next_run(tmp_path: Path) -> None:
    """*Prepare*: A cron loop stored with doubled spaces, due at a known time.
    *Do*: Update its prompt with the same cron written with single spaces.
    *Assert*: The schedule counts as unchanged, so the next run is kept.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create_schedule(
        ScheduledLoopSchedule(interval_seconds=None, cron="0  9 * * 1-5"),
        "check the build",
    )
    await loops.replace([created.model_copy(update={"next_fire_at": 1234.0})])

    # Do
    updated = await loops.update(created.id, "check the tests", cron="0 9 * * 1-5")

    # Assert
    assert updated.next_fire_at == 1234.0


@pytest.mark.asyncio
async def test_updating_a_loop_schedule_counts_its_next_run_from_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A loop every ten minutes, due at a known time.
    *Do*: Change it to every hour, then to a cron, at a fixed time.
    *Assert*: Each new schedule replaces the old one and its next run counts from now.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")
    await loops.replace([created.model_copy(update={"next_fire_at": 1234.0})])
    monkeypatch.setattr(scheduled_loops_module.time, "time", lambda: 10_000.0)

    # Do
    hourly = await loops.update(created.id, "check the build", interval="1h")
    cron = await loops.update(created.id, "check the build", cron=" 0 9 * * 1-5 ")

    # Assert
    assert (hourly.interval_seconds, hourly.cron, hourly.next_fire_at) == (
        3600,
        None,
        13_600.0,
    )
    assert (cron.interval_seconds, cron.cron) == (None, "0 9 * * 1-5")
    assert cron.next_fire_at > 10_000.0
    assert await loops.list() == [cron]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("loop_id", "prompt", "interval", "message"),
    [
        ("missing", "check the build", "10m", "No scheduled loop with id `missing`."),
        (None, "/compact", "10m", "Prompt cannot start with '/'."),
        (None, "check the build", "5s", "Interval must be at least 30s."),
        (None, "check the build", "366d", "Interval must be at most 365d."),
    ],
)
async def test_an_invalid_loop_update_changes_nothing(
    tmp_path: Path, loop_id: str | None, prompt: str, interval: str, message: str
) -> None:
    """*Prepare*: A store with one loop.
    *Do*: Update an unknown loop, or the loop with an invalid prompt or interval.
    *Assert*: The update is refused with a readable reason and the loop is unchanged.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")

    # Do / Assert
    with pytest.raises(LoopError) as caught:
        await loops.update(loop_id or created.id, prompt, interval=interval)
    assert str(caught.value) == message
    assert await loops.list() == [created]


@pytest.mark.asyncio
async def test_running_a_loop_now_makes_it_due_then_it_keeps_its_schedule(
    tmp_path: Path,
) -> None:
    """*Prepare*: A loop every ten minutes, next due far in the future.
    *Do*: Run it now, then mark it fired as the runner does.
    *Assert*: It is due at once, and its next run is one interval after the fire.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")
    await loops.replace([created.model_copy(update={"next_fire_at": 99_999.0})])

    # Do
    due = await loops.run_now(created.id, now=1_000.0)
    picked = await loops.due(now=1_000.0)
    fired = await loops.mark_fired(created.id, now=1_000.0)

    # Assert
    assert due.next_fire_at == 1_000.0
    assert picked == due
    assert fired is not None
    assert (fired.id, fired.prompt, fired.next_fire_at) == (
        created.id,
        "check the build",
        1_600.0,
    )


@pytest.mark.asyncio
async def test_running_an_unknown_loop_is_refused(tmp_path: Path) -> None:
    """*Prepare*: A store with one loop.
    *Do*: Run a loop id it does not have.
    *Assert*: The run is refused with a readable reason and the loop is unchanged.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")

    # Do / Assert
    with pytest.raises(LoopError) as caught:
        await loops.run_now("missing")
    assert str(caught.value) == "No scheduled loop with id `missing`."
    assert await loops.list() == [created]


def test_a_paused_next_run_is_a_time_windows_can_convert_to_local() -> None:
    """*Prepare*: The next run a paused loop stores, which an older build lists
    as a local time since it does not know `paused`.
    *Do*: Compare it with the last instant Windows' localtime accepts.
    *Assert*: It is 2999-01-01 UTC and stays within that limit in any timezone.
    """
    # Prepare
    windows_last_local_time = 32_535_215_999.0  # 3000-12-31 23:59:59 UTC
    widest_utc_offset = 14 * 3600.0

    # Do
    paused_until = datetime.fromtimestamp(scheduled_loops_module.PAUSED_UNTIL, UTC)

    # Assert
    assert paused_until == datetime(2999, 1, 1, tzinfo=UTC)
    assert (
        scheduled_loops_module.PAUSED_UNTIL + widest_utc_offset
        <= windows_last_local_time
    )


@pytest.mark.asyncio
async def test_a_paused_loop_never_comes_due_and_stays_paused_on_restore(
    tmp_path: Path,
) -> None:
    """*Prepare*: A persistent store with one due loop, paused.
    *Do*: Look for a due loop, run it, change its schedule, then restore.
    *Assert*: It is never due, run is refused, the edit and the restore keep it
    paused.
    """
    # Prepare
    path = tmp_path / "scheduled-loops.json"
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)
    created = await loops.create("10m", "check the build")
    paused = await loops.set_paused(created.id, True)

    # Do
    due = await loops.due(now=created.next_fire_at + 86_400.0)
    with pytest.raises(LoopError) as caught:
        await loops.run_now(created.id)
    edited = await loops.update(
        created.id, schedule=ScheduledLoopSchedule(interval_seconds=60, cron=None)
    )
    restored = UnifiedScheduledLoops(path, persistent=lambda: True)
    await restored.restore()

    # Assert
    assert paused.paused
    assert due is None
    assert str(caught.value) == "Resume the loop to run it."
    assert edited.paused
    assert edited.interval_seconds == 60
    assert await restored.list() == [edited]


@pytest.mark.asyncio
async def test_resuming_a_loop_schedules_its_next_run_from_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A paused 10m loop.
    *Do*: Resume it at t=5000.
    *Assert*: It is no longer paused and runs 10m later, not at its old time.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")
    await loops.set_paused(created.id, True)
    monkeypatch.setattr(scheduled_loops_module.time, "time", lambda: 5_000.0)

    # Do
    resumed = await loops.set_paused(created.id, False)

    # Assert
    assert not resumed.paused
    assert resumed.next_fire_at == 5_600.0
    assert await loops.due(now=5_600.0) == resumed


def test_a_missing_loop_store_loads_as_none(tmp_path: Path) -> None:
    assert load_stored_loops(stored_loops_path(tmp_path, "gone")) is None


def test_a_corrupt_loop_store_raises_on_load_and_reads_as_no_loops(
    tmp_path: Path,
) -> None:
    path = stored_loops_path(tmp_path, "broken")
    path.parent.mkdir(parents=True)
    path.write_text("{not json")

    with pytest.raises(ValueError):
        load_stored_loops(path)
    assert read_stored_loops(path) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cron", [None, "0 9 * * 1-5"])
async def test_prompt_update_preserves_schedule_and_survives_restore(
    tmp_path: Path, cron: str | None
) -> None:
    """Editing a prompt keeps the existing identity, recurrence and deadline."""
    path = tmp_path / "scheduled-loops.json"
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)
    created = await (
        loops.create_schedule(
            ScheduledLoopSchedule(interval_seconds=None, cron=cron), "original"
        )
        if cron is not None
        else loops.create("30s", "original")
    )

    updated = await loops.update(created.id, "  edited\nprompt  ")

    assert updated.prompt == "edited\nprompt"
    assert updated.model_dump(exclude={"prompt"}) == created.model_dump(
        exclude={"prompt"}
    )
    restored = UnifiedScheduledLoops(path, persistent=lambda: True)
    await restored.restore()
    assert await restored.list() == [updated]
    updated.prompt = "caller mutation"
    assert (await loops.list())[0].prompt == "edited\nprompt"


@pytest.mark.asyncio
async def test_prompt_update_is_retry_safe_and_rejects_stale_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost response can be retried, but cannot overwrite a different edit."""
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: True
    )
    created = await loops.create("30s", "original")
    updated = await loops.update(created.id, "edited", expected_prompt="original")

    async def fail_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(scheduled_loops_module, "atomic_replace", fail_write)
    assert (
        await loops.update(created.id, "  edited  ", expected_prompt="original")
        == updated
    )
    with pytest.raises(scheduled_loops_module.ScheduledLoopConflictError):
        await loops.update(created.id, "stale edit", expected_prompt="original")
    with pytest.raises(ScheduledLoopStoreError):
        await loops.update(created.id, "new edit", expected_prompt="edited")
    assert await loops.list() == [updated]


@pytest.mark.asyncio
async def test_schedule_update_is_atomic_and_recalculates_only_changed_recurrence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A schedule edit keeps identity and resets its deadline from the edit time."""
    path = tmp_path / "scheduled-loops.json"
    loops = UnifiedScheduledLoops(path, persistent=lambda: True)
    monkeypatch.setattr(scheduled_loops_module.time, "time", lambda: 100.0)
    original = await loops.create("30s", "original")
    monkeypatch.setattr(scheduled_loops_module.time, "time", lambda: 200.0)
    schedule = scheduled_loops_module.ScheduledLoopSchedule(
        interval_seconds=60, cron=None
    )
    updated = await loops.update(original.id, "edited", schedule=schedule)
    assert updated.id == original.id
    assert updated.created_at == 100.0
    assert updated.next_fire_at == 260.0
    assert updated.interval_seconds == 60
    assert updated.prompt == "edited"
    monkeypatch.setattr(scheduled_loops_module.time, "time", lambda: 300.0)
    prompt_only = await loops.update(original.id, "prompt only", schedule=schedule)
    assert prompt_only.next_fire_at == 260.0
    restored = UnifiedScheduledLoops(path, persistent=lambda: True)
    await restored.restore()
    assert await restored.list() == [prompt_only]


@pytest.mark.asyncio
async def test_full_loop_update_switches_schedule_and_compares_without_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retries tolerate firing; stale recurrence changes cannot clobber another edit."""
    loops = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: True)
    original = await loops.create("30s", "original")
    interval = scheduled_loops_module.ScheduledLoopSchedule(
        interval_seconds=30, cron=None
    )
    cron = scheduled_loops_module.ScheduledLoopSchedule(
        interval_seconds=None, cron="  0   9 * * 1-5  "
    )
    edited = await loops.update(
        original.id,
        "edited",
        schedule=cron,
        expected_prompt="original",
        expected_schedule=interval,
    )
    assert edited.cron == "0 9 * * 1-5"
    assert edited.interval_seconds is None
    assert edited.created_at == original.created_at
    fired = await loops.mark_fired(original.id, now=edited.next_fire_at)
    assert fired is not None
    assert (
        await loops.update(
            original.id,
            "edited",
            schedule=cron,
            expected_prompt="original",
            expected_schedule=interval,
        )
        == fired
    )
    with pytest.raises(scheduled_loops_module.ScheduledLoopConflictError):
        await loops.update(
            original.id,
            "edited",
            schedule=interval,
            expected_prompt="edited",
            expected_schedule=interval,
        )

    async def fail_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(scheduled_loops_module, "atomic_replace", fail_write)
    with pytest.raises(ScheduledLoopStoreError):
        await loops.update(original.id, "edited again", schedule=interval)
    assert await loops.list() == [fired]


@pytest.mark.asyncio
async def test_cron_edit_uses_edit_time_and_normalized_noop_keeps_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cron edits use the current calendar; whitespace-only edits do not reschedule."""
    from datetime import datetime

    before = datetime(2026, 1, 1, 8).timestamp()
    edited_at = datetime(2026, 1, 2, 10).timestamp()
    monkeypatch.setattr(scheduled_loops_module.time, "time", lambda: before)
    loops = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    original = await loops.create_schedule(
        ScheduledLoopSchedule(interval_seconds=None, cron="0   9 * * *"), "original"
    )
    same = scheduled_loops_module.ScheduledLoopSchedule(
        interval_seconds=None, cron="0 9 * * *"
    )
    monkeypatch.setattr(scheduled_loops_module.time, "time", lambda: edited_at)
    prompt_only = await loops.update(original.id, "edited", schedule=same)
    assert prompt_only.next_fire_at == original.next_fire_at
    changed = await loops.update(
        original.id,
        "edited",
        schedule=scheduled_loops_module.ScheduledLoopSchedule(
            interval_seconds=None, cron="0 11 * * *"
        ),
        expected_schedule=same,
    )
    assert changed.next_fire_at == datetime(2026, 1, 2, 11).timestamp()
    assert changed.created_at == before


@pytest.mark.asyncio
@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("cron", [None, "0 9 * * *"])
async def test_admitted_occurrence_advances_after_prompt_only_edit(
    tmp_path: Path, defer: bool, cron: str | None
) -> None:
    loops = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: True)
    admitted = await (
        loops.create("30s", "original")
        if cron is None
        else loops.create_schedule(
            ScheduledLoopSchedule(interval_seconds=None, cron=cron), "original"
        )
    )
    edited = await loops.update(admitted.id, "edited after admission")

    if defer:
        await loops.defer(admitted.id, now=admitted.next_fire_at, expected=admitted)
    else:
        fired = await loops.mark_fired(
            admitted.id, now=admitted.next_fire_at, expected=admitted
        )
        assert fired is not None

    current = (await loops.list())[0]
    assert current.prompt == edited.prompt
    assert current.next_fire_at == edited.next_fire_after(admitted.next_fire_at)
    assert await loops.due(now=admitted.next_fire_at) is None
    if not defer:
        restored = UnifiedScheduledLoops(
            tmp_path / "loops.json", persistent=lambda: True
        )
        await restored.restore()
        assert await restored.list() == [current]


@pytest.mark.asyncio
async def test_attempted_old_occurrence_cannot_reschedule_a_committed_edit(
    tmp_path: Path,
) -> None:
    loops = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)
    old = await loops.create("30s", "old")
    edited = await loops.update(
        old.id,
        "new",
        schedule=scheduled_loops_module.ScheduledLoopSchedule(
            interval_seconds=3600, cron=None
        ),
    )
    assert await loops.mark_fired(old.id, now=100, expected=old) is None
    await loops.defer(old.id, now=100, expected=old)
    assert await loops.list() == [edited]


@pytest.mark.asyncio
async def test_a_typed_schedule_over_a_year_is_refused(tmp_path: Path) -> None:
    """*Prepare*: A store with one loop.
    *Do*: Update it to an interval over a year, as an edit or as a new loop.
    *Assert*: Both are refused with a readable reason and nothing changes.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")
    too_long = 365 * 86_400 + 1

    # Do / Assert
    with pytest.raises(LoopError, match="at most 365d"):
        await loops.update(
            created.id,
            "check the build",
            schedule=ScheduledLoopSchedule(interval_seconds=too_long, cron=None),
        )
    with pytest.raises(LoopError, match="at most 365d"):
        await loops.create_schedule(
            ScheduledLoopSchedule(interval_seconds=too_long, cron=None),
            "check the build",
        )
    assert await loops.list() == [created]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("Check CI\nRead failures.", "Check CI\nRead failures.\n"),
        ("Check CI\nRead failures.", "Check CI\r\nRead failures.\r\n"),
        ("Check CI\r\nRead failures.", "  Check CI\nRead failures."),
    ],
)
async def test_an_expected_prompt_differing_only_in_line_endings_is_not_stale(
    tmp_path: Path, stored: str, expected: str
) -> None:
    """*Prepare*: A loop whose prompt was stored trimmed.
    *Do*: Edit it naming its prompt with a trailing newline, CRLF line
    endings or outer spaces.
    *Assert*: The base matches, so the edit applies; a different prompt is
    still stale.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", stored)
    schedule = ScheduledLoopSchedule(interval_seconds=600, cron=None)

    # Do
    updated = await loops.update(
        created.id,
        "Check CI hourly",
        schedule=schedule,
        expected_prompt=expected,
        expected_schedule=schedule,
    )

    # Assert
    assert updated.prompt == "Check CI hourly"
    with pytest.raises(scheduled_loops_module.ScheduledLoopConflictError):
        await loops.update(
            created.id,
            "Check CI daily",
            schedule=schedule,
            expected_prompt=expected,
            expected_schedule=schedule,
        )


@pytest.mark.asyncio
async def test_an_older_clients_unchanged_interval_string_keeps_a_loop_over_a_year(
    tmp_path: Path,
) -> None:
    """*Prepare*: A loop stored every 400 days, before the yearly cap.
    *Do*: Send an older client's `400d` string with a new prompt, then `401d`,
    then create a `400d` loop.
    *Assert*: The unchanged string keeps the schedule and next run; a changed
    one and a new loop are refused as over a year.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")
    stored = created.model_copy(
        update={"interval_seconds": 400 * 86_400, "next_fire_at": 1e12}
    )
    await loops.replace([stored])

    # Do
    updated = await loops.update(created.id, "check the tests", interval="400d")

    # Assert
    assert (updated.prompt, updated.interval_seconds, updated.next_fire_at) == (
        "check the tests",
        400 * 86_400,
        1e12,
    )
    with pytest.raises(LoopError, match="at most 365d"):
        await loops.update(created.id, "check the tests", interval="401d")
    with pytest.raises(LoopError, match="at most 365d"):
        await loops.create("400d", "check the build")
    assert await loops.list() == [updated]


@pytest.mark.asyncio
async def test_a_loop_stored_over_a_year_keeps_its_schedule_on_a_prompt_edit(
    tmp_path: Path,
) -> None:
    """*Prepare*: A loop stored before the yearly cap, far in the future.
    *Do*: Edit only its prompt, sending its schedule back as the base.
    *Assert*: The prompt changes; the schedule and next run stay.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")
    stored = created.model_copy(
        update={"interval_seconds": 10**12, "next_fire_at": 1e15}
    )
    await loops.replace([stored])
    schedule = ScheduledLoopSchedule(interval_seconds=10**12, cron=None)

    # Do
    updated = await loops.update(
        created.id,
        "check the tests",
        schedule=schedule,
        expected_prompt=stored.prompt,
        expected_schedule=schedule,
    )

    # Assert
    assert (updated.prompt, updated.interval_seconds, updated.next_fire_at) == (
        "check the tests",
        10**12,
        1e15,
    )


@pytest.mark.asyncio
async def test_a_prompt_edit_leaves_a_spaced_cron_due_for_the_occurrence_in_flight(
    tmp_path: Path,
) -> None:
    """*Prepare*: A cron loop written with doubled spaces, snapshotted as due.
    *Do*: Edit only its prompt with its schedule as the base, then mark the
    snapshotted occurrence fired.
    *Assert*: The schedule reads the same, so the occurrence reschedules the loop.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create_schedule(
        ScheduledLoopSchedule(interval_seconds=None, cron="0  9 * * 1-5"),
        "check the build",
    )
    scheduled = (await loops.list())[0]
    schedule = ScheduledLoopSchedule(interval_seconds=None, cron="0  9 * * 1-5")

    # Do
    edited = await loops.update(
        created.id,
        "check the tests",
        schedule=schedule,
        expected_prompt="check the build",
        expected_schedule=schedule,
    )
    fired = await loops.mark_fired(created.id, expected=scheduled)

    # Assert
    assert fired is not None
    assert fired.prompt == "check the tests"
    assert edited.cron == scheduled.cron == "0 9 * * 1-5"


def test_a_stored_cron_reads_with_single_spaces() -> None:
    stored = ScheduledPrompt.model_validate({
        "id": "loop-1",
        "prompt": "check the build",
        "cron": " 0  9\t* * 1-5 ",
        "next_fire_at": 1.0,
        "created_at": 1.0,
    })

    assert stored.cron == "0 9 * * 1-5"


@pytest.mark.asyncio
async def test_a_stale_edit_of_a_loop_over_a_year_conflicts_instead_of_hitting_the_cap(
    tmp_path: Path,
) -> None:
    """*Prepare*: A loop stored every 400 days, before the yearly cap, then
    switched to a weekly cron by another editor.
    *Do*: Save a prompt-only edit made from the 400-day loop, sending its
    schedule back with it as the base.
    *Assert*: The edit conflicts, so a reload can fix it, and the loop is unchanged.
    """
    # Prepare
    loops = UnifiedScheduledLoops(
        tmp_path / "scheduled-loops.json", persistent=lambda: False
    )
    created = await loops.create("10m", "check the build")
    yearly = ScheduledLoopSchedule(interval_seconds=400 * 86_400, cron=None)
    await loops.replace([
        created.model_copy(
            update={"interval_seconds": yearly.interval_seconds, "next_fire_at": 1e12}
        )
    ])
    weekly = await loops.update(
        created.id,
        schedule=ScheduledLoopSchedule(interval_seconds=None, cron="0 9 * * 1"),
    )

    # Do
    with pytest.raises(scheduled_loops_module.ScheduledLoopConflictError):
        await loops.update(
            created.id,
            "check the tests",
            schedule=yearly,
            expected_prompt="check the build",
            expected_schedule=yearly,
        )

    # Assert
    assert await loops.list() == [weekly]


@pytest.mark.asyncio
async def test_scheduled_loops_persist_runs_file_prep_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    loop_thread = threading.get_ident()
    touch_threads: list[int] = []
    real_touch = Path.touch

    def tracked_touch(self: Path, *args: object, **kwargs: object) -> None:
        if self.name in {"loops.json", "loops.origins.json"}:
            touch_threads.append(threading.get_ident())
        real_touch(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "touch", tracked_touch)
    loops = UnifiedScheduledLoops(
        tmp_path / "nested" / "loops.json", persistent=lambda: True
    )
    await loops.create("1m", "check off loop")

    assert touch_threads
    assert all(tid != loop_thread for tid in touch_threads)
