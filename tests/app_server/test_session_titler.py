"""The Session titler: what it does with what the Session follower reports."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from itertools import count
from pathlib import Path

import pytest

from tests.conftest import build_test_vibe_config
from vibe.app_server._session_follower import EndedTurn
from vibe.app_server._session_titler import (
    SessionTitler,
    auto_titles_enabled,
    title_completion,
    title_model,
)
from vibe.app_server._session_titles import TitleRequest
from vibe.app_server.models import (
    CommittedGenerationOutcome,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    TextContentBlock,
)
from vibe.core.config import ModelConfig

_IDS = count()


def _user(text: str) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=f"user-{next(_IDS)}",
        session_id="s1",
        turn_id="t1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="user",
        content=[TextContentBlock(text=text)],
        source="turn_start",
    )


def _assistant(text: str) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=f"assistant-{next(_IDS)}",
        session_id="s1",
        turn_id="t1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="assistant",
        content=[TextContentBlock(text=text)],
        source="harness",
        outcome=CommittedGenerationOutcome(),
    )


class _FakeSession:
    """The Session a titler reads and writes, in memory."""

    def __init__(
        self, *, title: str | None = None, replies: Sequence[str | None] = ("Title",)
    ) -> None:
        self.title = title
        self.history: list[PublicHistoryEntry] = []
        self.replies = list(replies)
        self.requests: list[TitleRequest] = []
        self.commits: list[tuple[str, str | None]] = []
        self.release = asyncio.Event()
        self.release.set()
        self.call_started = asyncio.Event()
        self.enabled = True
        # Set to hold each commit until it is released.
        self.commit_started = asyncio.Event()
        self.commit_gate: asyncio.Event | None = None
        # Moves on with each history reset, as the adapter's does.
        self.generation = 0
        # Checked by the commit, as the app server's commit checks it under
        # the title lock.
        self.titler: SessionTitler | None = None
        self.history_reads = 0

    async def read_title(self) -> str | None:
        return self.title

    async def read_history(self) -> Sequence[PublicHistoryEntry]:
        self.history_reads += 1
        return list(self.history)

    def rewind(self, keep: int) -> None:
        """Remove history entries past ``keep``, as an in-place rewind does."""
        self.history = self.history[:keep]
        self.generation += 1

    async def complete(self, request: TitleRequest) -> str | None:
        self.requests.append(request)
        self.call_started.set()
        await self.release.wait()
        return self.replies.pop(0) if self.replies else None

    async def commit(self, title: str, expected: str | None, generation: int) -> bool:
        self.commit_started.set()
        if self.commit_gate is not None:
            await self.commit_gate.wait()
        if self.titler is not None and self.titler.stopped:
            return False
        if generation != self.generation:
            return False
        self.commits.append((title, expected))
        if self.title != expected:
            return False
        self.title = title
        return True


def _titler(session: _FakeSession) -> tuple[SessionTitler, SessionTitler]:
    """The titler, twice: once to act on, once as the follower that feeds it."""
    titler = SessionTitler(
        "s1",
        read_title=session.read_title,
        read_history=session.read_history,
        history_generation=lambda: session.generation,
        complete=session.complete,
        commit=session.commit,
        enabled=lambda: session.enabled,
    )
    session.titler = titler
    return titler, titler


def _add(
    session: _FakeSession, follower: SessionTitler, entry: PublicHistoryEntry
) -> None:
    session.history.append(entry)
    follower.entry_reported(entry)


def _end_turn(follower: SessionTitler) -> None:
    follower.turn_ended(EndedTurn(turn_id="t1", turn=None))


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_the_first_turn_end_writes_a_title() -> None:
    # Prepare
    session = _FakeSession(replies=["Flaky login test"])
    _, follower = _titler(session)
    _add(session, follower, _user("the login test is flaky"))
    _add(session, follower, _assistant("Looking into it"))

    # Do
    _end_turn(follower)
    await _settle()

    # Assert
    assert session.title == "Flaky login test"
    assert session.commits == [("Flaky login test", None)]
    assert "the login test is flaky" in session.requests[0].user_content


@pytest.mark.asyncio
async def test_a_confirmation_runs_six_steps_later_and_then_no_more() -> None:
    # Prepare
    session = _FakeSession(replies=["First", "Sharper", "Never"])
    _, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await _settle()

    # Do
    for index in range(12):
        _add(session, follower, _assistant(f"step {index}"))
        await _settle()
    _end_turn(follower)
    await _settle()

    # Assert
    assert session.title == "Sharper"
    assert len(session.requests) == 2
    assert "Current title: First" in session.requests[1].user_content


@pytest.mark.asyncio
async def test_one_call_runs_at_a_time() -> None:
    # Prepare
    session = _FakeSession(replies=["Title"])
    session.release.clear()
    _, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.call_started.wait()

    # Do
    _end_turn(follower)
    for index in range(7):
        _add(session, follower, _assistant(f"step {index}"))
    await _settle()

    # Assert
    assert len(session.requests) == 1


@pytest.mark.asyncio
async def test_a_stop_during_a_call_drops_its_reply() -> None:
    # Prepare
    session = _FakeSession(replies=["Generated"])
    session.release.clear()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.call_started.wait()

    # Do: a rename stops the titler; its call goes on.
    titler.stop()
    session.release.set()
    await _settle()

    # Assert: the call ran to its end and its commit dropped the title.
    assert session.title is None
    assert session.commits == []
    assert not titler.generating


@pytest.mark.asyncio
async def test_a_session_that_opens_titled_is_never_titled_again() -> None:
    # Prepare
    session = _FakeSession(title="Kept", replies=["Replaced"])
    _, follower = _titler(session)
    _add(session, follower, _user("hello"))

    # Do
    _end_turn(follower)
    for index in range(8):
        _add(session, follower, _assistant(f"step {index}"))
    await _settle()

    # Assert
    assert session.title == "Kept"
    assert session.requests == []


@pytest.mark.asyncio
async def test_a_disabled_titler_makes_no_call() -> None:
    # Prepare
    session = _FakeSession()
    session.enabled = False
    _, follower = _titler(session)
    _add(session, follower, _user("hello"))

    # Do
    _end_turn(follower)
    await _settle()

    # Assert
    assert session.requests == []


@pytest.mark.asyncio
async def test_a_rewind_during_a_call_drops_its_title_and_gives_the_attempt_back() -> (
    None
):
    # Prepare
    session = _FakeSession(replies=["Stale", "Fresh"])
    session.release.clear()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _add(session, follower, _assistant("hi"))
    _end_turn(follower)
    await session.call_started.wait()

    # Do: the rewind removes the answer while the call runs, then a Turn ends.
    session.rewind(keep=1)
    follower.history_reset()
    session.release.set()
    await _settle()
    _end_turn(follower)
    await _settle()

    # Assert: the stale title is dropped; the next Turn end writes a first
    # title from the history that remains.
    assert session.commits == [("Fresh", None)]
    assert session.title == "Fresh"
    assert len(session.requests) == 2
    assert "assistant: hi" not in session.requests[1].user_content
    assert not titler.generating


@pytest.mark.asyncio
async def test_a_reply_identical_to_the_title_writes_nothing() -> None:
    # Prepare
    session = _FakeSession(replies=["Same", "Same"])
    _, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await _settle()

    # Do
    for index in range(6):
        _add(session, follower, _assistant(f"step {index}"))
        await _settle()

    # Assert: the confirmation ran, and its identical reply wrote nothing.
    assert len(session.requests) == 2
    assert session.commits == [("Same", None)]


@pytest.mark.parametrize(
    ("entrypoint", "expected"),
    [
        ("cli", True),
        ("desktop", True),
        ("acp", True),
        ("programmatic", False),
        ("unknown", False),
    ],
)
def test_only_interactive_entrypoints_get_titles(
    entrypoint: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    monkeypatch.delenv("VIBE_TEST_DISABLE_AUTO_TITLE", raising=False)
    config = build_test_vibe_config()

    # Do
    enabled = auto_titles_enabled(config, entrypoint)

    # Assert
    assert enabled is expected


def test_titles_follow_generate_titles_and_the_test_kill_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    monkeypatch.delenv("VIBE_TEST_DISABLE_AUTO_TITLE", raising=False)
    off = build_test_vibe_config(session_logging={"generate_titles": False})
    on = build_test_vibe_config()

    # Do
    disabled_by_config = auto_titles_enabled(off, "cli")
    monkeypatch.setenv("VIBE_TEST_DISABLE_AUTO_TITLE", "1")
    disabled_by_env = auto_titles_enabled(on, "cli")

    # Assert
    assert disabled_by_config is False
    assert disabled_by_env is False


@pytest.mark.parametrize(
    ("thinking_levels", "expected"),
    [(["off", "high"], "off"), (["low", "high", "max"], None)],
    ids=["offers-off", "reasoning-only"],
)
def test_the_title_model_turns_thinking_off_only_when_offered(
    thinking_levels: list[str], expected: str | None
) -> None:
    # Prepare
    base = build_test_vibe_config()
    active = base.get_active_model()
    model = active.model_copy(update={"thinking_levels": thinking_levels})
    config = build_test_vibe_config(models=[model], active_model=model.alias)

    # Do
    chosen, provider, thinking = title_model(config)

    # Assert
    assert chosen.name == active.name
    assert provider.name == active.provider
    assert thinking == expected


def test_the_title_model_prefers_utility_models_title() -> None:
    # Prepare
    base = build_test_vibe_config()
    active = base.get_active_model()
    titles = ModelConfig(name="title-model", provider=active.provider, alias="titles")
    config = build_test_vibe_config(
        models=[active, titles],
        active_model=active.alias,
        utility_models={"title": "titles"},
    )

    # Do
    chosen, _, _ = title_model(config)

    # Assert
    assert chosen.name == "title-model"


@pytest.mark.asyncio
async def test_the_title_call_uses_the_title_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    config = build_test_vibe_config()
    calls: list[dict[str, object]] = []

    async def fake_run_utility_completion(**kwargs: object) -> str:
        calls.append(kwargs)
        return "A title"

    monkeypatch.setattr(
        "vibe.app_server._session_titler.run_utility_completion",
        fake_run_utility_completion,
    )
    complete = title_completion(
        config=lambda: config,
        session_id="s1",
        credentials=lambda: None,
        telemetry=None,
        launch_context=lambda: None,
    )

    # Do
    reply = await complete(
        TitleRequest(
            user_content="user: hi",
            max_tokens=1024,
            request_timeout_seconds=6.0,
            retry_budget_seconds=10.0,
        )
    )

    # Assert
    assert reply == "A title"
    (call,) = calls
    assert call["system_prompt"] == config.title_prompt
    assert call["session_id"] == "s1"
    assert call["max_tokens"] == 1024
    assert call["use_model_temperature"] is True
    assert "total_timeout_seconds" not in call
    assert call["fixed_model"] == (
        config.get_active_model(),
        config.get_provider_for_model(config.get_active_model()),
    )


@pytest.mark.asyncio
async def test_the_title_call_sends_a_custom_title_prompt(
    monkeypatch: pytest.MonkeyPatch, mock_prompts_dirs: tuple[Path, Path]
) -> None:
    # Prepare: a title prompt in the user's prompts folder, named by the config.
    _, user_prompts = mock_prompts_dirs
    (user_prompts / "terse_titles.md").write_text("Reply with one word.")
    config = build_test_vibe_config(title_prompt_id="terse_titles")
    calls: list[dict[str, object]] = []

    async def fake_run_utility_completion(**kwargs: object) -> str:
        calls.append(kwargs)
        return "Login"

    monkeypatch.setattr(
        "vibe.app_server._session_titler.run_utility_completion",
        fake_run_utility_completion,
    )
    complete = title_completion(
        config=lambda: config,
        session_id="s1",
        credentials=lambda: None,
        telemetry=None,
        launch_context=lambda: None,
    )

    # Do
    await complete(
        TitleRequest(
            user_content="user: hi",
            max_tokens=1024,
            request_timeout_seconds=6.0,
            retry_budget_seconds=10.0,
        )
    )

    # Assert
    (call,) = calls
    assert call["system_prompt"] == "Reply with one word."


@pytest.mark.asyncio
async def test_a_history_reset_before_any_tick_reads_the_session_once() -> None:
    # Prepare: a reopened Session with a Turn already in its history.
    session = _FakeSession(replies=["First title"])
    session.history = [_user("hello"), _assistant("hi")]
    titler, follower = _titler(session)

    # Do: the follower's start reports a reset, then the next Turn ends.
    follower.history_reset()
    await _settle()
    _end_turn(follower)
    await _settle()

    # Assert
    assert session.title == "First title"
    assert len(session.requests) == 1
    assert "user: hello" in session.requests[0].user_content
    assert not titler.generating


@pytest.mark.asyncio
async def test_a_confirmation_due_during_a_call_runs_once_it_ends() -> None:
    # Prepare: the first call runs while the Session reaches the confirmation.
    session = _FakeSession(replies=["First", "Sharper"])
    session.release.clear()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.call_started.wait()
    for index in range(6):
        _add(session, follower, _assistant(f"step {index}"))
    _end_turn(follower)

    # Do: the first call ends, and the Session then sits idle.
    session.release.set()
    await _settle()

    # Assert
    assert session.title == "Sharper"
    assert len(session.requests) == 2
    assert not titler.generating


@pytest.mark.asyncio
async def test_a_close_ends_a_running_call_without_waiting_for_the_model() -> None:
    # Prepare: a call waits on the model.
    session = _FakeSession(replies=["Never written"])
    session.release.clear()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.call_started.wait()

    # Do
    async with asyncio.timeout(1):
        await titler.close()

    # Assert
    assert not titler.generating
    assert session.commits == []
    assert titler.stopped


@pytest.mark.asyncio
async def test_a_close_lets_a_commit_underway_finish() -> None:
    # Prepare: the commit waits for the title lock.
    session = _FakeSession(replies=["Written"])
    session.commit_gate = asyncio.Event()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.commit_started.wait()

    # Do
    closing = asyncio.ensure_future(titler.close())
    await _settle()
    still_closing = not closing.done()
    session.commit_gate.set()
    await closing

    # Assert: the close waited for the commit, which saw the titler stopped.
    assert still_closing
    assert session.commits == []
    assert not titler.generating


@pytest.mark.asyncio
async def test_a_titled_session_never_reads_its_history() -> None:
    # Prepare: a reopened Session that already has a title.
    session = _FakeSession(title="Kept")
    session.history = [_user("hello"), _assistant("hi")]
    _, follower = _titler(session)

    # Do
    _end_turn(follower)
    follower.history_reset()
    await _settle()

    # Assert
    assert session.history_reads == 0
    assert session.requests == []


@pytest.mark.asyncio
async def test_a_session_without_titles_reads_nothing() -> None:
    # Prepare
    session = _FakeSession()
    session.enabled = False
    session.history = [_user("hello")]
    _, follower = _titler(session)

    # Do
    _end_turn(follower)
    follower.history_reset()
    await _settle()

    # Assert
    assert session.history_reads == 0
    assert session.requests == []


@pytest.mark.asyncio
async def test_a_stream_gap_recounts_from_a_fresh_read() -> None:
    # Prepare: entries the follower missed while it was behind its stream.
    session = _FakeSession(replies=["First title"])
    _, follower = _titler(session)
    _add(session, follower, _user("hello"))
    await _settle()
    session.history.extend(_assistant(f"missed {index}") for index in range(3))

    # Do: the follower reads the Session again and reports a reset.
    follower.history_reset()
    await _settle()

    # Assert: the recount sees the missed steps, so the first title is due.
    assert session.title == "First title"
    assert len(session.requests) == 1
    assert "missed 2" in session.requests[0].user_content


@pytest.mark.asyncio
async def test_a_rewind_gives_back_an_attempt_that_found_no_title() -> None:
    # Prepare: the first title is written; the confirmation runs.
    session = _FakeSession(replies=["First", None, "Sharper"])
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await _settle()
    session.release.clear()
    session.call_started.clear()
    for index in range(6):
        _add(session, follower, _assistant(f"step {index}"))
    await session.call_started.wait()

    # Do: a rewind lands while the confirmation finds no title.
    titler.rewind_started()
    session.rewind(keep=4)
    titler.rewind_ended(landed=True)
    follower.history_reset()
    session.release.set()
    await _settle()
    for index in range(6):
        _add(session, follower, _assistant(f"again {index}"))
        await _settle()

    # Assert: the failed attempt was given back, so a confirmation still runs.
    assert len(session.requests) == 3
    assert session.title == "Sharper"


@pytest.mark.asyncio
async def test_no_call_starts_while_a_rewind_is_under_way() -> None:
    # Prepare: a call runs with the confirmation already due behind it.
    session = _FakeSession(replies=["Stale", "Fresh"])
    session.release.clear()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.call_started.wait()
    for index in range(6):
        _add(session, follower, _assistant(f"step {index}"))

    # Do: the call ends while the rewind is under way; then the rewind lands.
    session.generation += 1
    titler.rewind_started()
    session.release.set()
    await _settle()
    _end_turn(follower)
    await _settle()
    calls_during_the_rewind = len(session.requests)
    session.history = session.history[:1]
    titler.rewind_ended(landed=True)
    await _settle()

    # Assert: nothing started from the history being removed; the recount
    # after the rewind wrote the first title from what remains.
    assert calls_during_the_rewind == 1
    assert session.commits == [("Fresh", None)]
    assert "step 0" not in session.requests[1].user_content


@pytest.mark.asyncio
async def test_a_close_right_after_the_model_answers_never_splits_the_commit() -> None:
    # Prepare: the model has answered and the commit is about to start.
    session = _FakeSession(replies=["Written"])
    session.commit_gate = asyncio.Event()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.commit_started.wait()

    # Do: the Session closes while the commit waits for the title lock.
    closing = asyncio.ensure_future(titler.close())
    await _settle()
    session.commit_gate.set()
    await closing

    # Assert: the commit was not cancelled; it ran and saw the titler stopped.
    assert session.commits == []
    assert not titler.generating


@pytest.mark.asyncio
async def test_a_failed_rewind_titles_from_the_unchanged_history() -> None:
    # Prepare: a call runs when a rewind starts.
    session = _FakeSession(replies=["Stale", "Kept history"])
    session.release.clear()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.call_started.wait()

    # Do: the rewind fails, so the follower reports no reset.
    session.generation += 1
    titler.rewind_started()
    session.release.set()
    await _settle()
    titler.rewind_ended(landed=False)
    await _settle()

    # Assert: the stale call's attempt came back, and the titler titled again
    # without waiting for a reset that never comes.
    assert session.commits == [("Kept history", None)]
    assert session.title == "Kept history"


@pytest.mark.asyncio
async def test_an_entry_during_a_rewind_reads_nothing() -> None:
    # Prepare
    session = _FakeSession(replies=["First title"])
    _, follower = _titler(session)
    _add(session, follower, _user("hello"))
    await _settle()
    reads_before = session.history_reads

    # Do: entries arrive while the rewind is under way.
    follower.rewind_started()
    _add(session, follower, _assistant("during the rewind"))
    _end_turn(follower)
    await _settle()

    # Assert
    assert session.history_reads == reads_before
    assert session.requests == []


@pytest.mark.asyncio
async def test_a_call_scheduled_before_a_rewind_drops_its_title() -> None:
    # Prepare: a call is due; its task has not run yet when the rewind starts.
    session = _FakeSession(replies=["Stale", "Fresh"])
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    await _settle()

    # Do
    _end_turn(follower)
    session.generation += 1
    titler.rewind_started()
    await _settle()
    titler.rewind_ended(landed=True)
    await _settle()

    # Assert: the scheduled call read the generation before the rewind, so its
    # title was dropped; the recount titled again.
    assert ("Stale", None) not in session.commits


@pytest.mark.asyncio
async def test_a_failed_rewind_restores_a_turn_end_given_back_late() -> None:
    # Prepare: a first title call runs, due only because a Turn ended.
    session = _FakeSession(replies=["Stale", "Retried"])
    session.release.clear()
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    await session.call_started.wait()

    # Do: the rewind fails and ends before the stale call does.
    session.generation += 1
    titler.rewind_started()
    titler.rewind_ended(landed=False)
    await _settle()
    session.release.set()
    await _settle()

    # Assert: the Turn end came back with the attempt, so the title is retried.
    assert session.commits == [("Retried", None)]
    assert session.title == "Retried"


@pytest.mark.asyncio
async def test_a_close_right_after_a_call_is_scheduled_makes_no_model_call() -> None:
    """*Prepare*: A titler whose first title is due, with a model that never
    answers until released.
    *Do*: End the Turn, so the call is scheduled, and close before it runs.
    *Assert*: The close returns without waiting, and no model call is made.
    """
    # Prepare
    session = _FakeSession(replies=["Never"])
    titler, follower = _titler(session)
    session.release.clear()
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    async with asyncio.timeout(5):
        while not titler.generating:
            await asyncio.sleep(0)

    # Do
    await asyncio.wait_for(titler.close(), timeout=1)

    # Assert
    assert session.requests == []
    assert session.commits == []


@pytest.mark.asyncio
async def test_a_close_waits_for_the_setup_read_to_end() -> None:
    """*Prepare*: A titler whose first history read waits until released.
    *Do*: End a Turn, so the setup reads the history, then close the titler.
    *Assert*: The close returns only once the read has ended, cancelled.
    """
    # Prepare
    session = _FakeSession()
    reading = asyncio.Event()
    read_ended = asyncio.Event()

    async def blocked_read() -> Sequence[PublicHistoryEntry]:
        reading.set()
        try:
            await asyncio.Event().wait()
        finally:
            read_ended.set()
        return []

    session.read_history = blocked_read  # type: ignore[method-assign]
    titler, follower = _titler(session)
    _add(session, follower, _user("hello"))
    _end_turn(follower)
    async with asyncio.timeout(5):
        await reading.wait()

    # Do
    await asyncio.wait_for(titler.close(), timeout=1)

    # Assert
    assert read_ended.is_set()
    assert session.requests == []
