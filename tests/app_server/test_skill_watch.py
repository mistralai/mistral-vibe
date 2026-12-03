from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
import contextlib
import functools
from pathlib import Path
import threading
import time

import anyio.to_thread
import pytest
import watchfiles

from vibe.app_server._skill_watch import (
    SharedSkillWatch,
    SkillWatchRoots,
    is_skill_change,
    skill_watch_roots,
)
from vibe.core.config.harness_files import HarnessFilesManager


def _trusted(root: Path) -> HarnessFilesManager:
    files = HarnessFilesManager(sources=("project",)).for_session(root)
    files.trust_store.trust_for_session(root)
    return files


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/repo/.vibe/skills/review/SKILL.md", True),
        ("/repo/.vibe/skills.toml", True),
        ("/repo/.vibe/skills/review", True),
        ("/repo/.agents", True),
        ("/repo/.vibe/skills/review/notes.md", False),
        ("/repo/src/main.py", False),
    ],
)
def test_only_changes_discovery_reads_count(path: str, expected: bool) -> None:
    assert is_skill_change(path, [Path("/repo/.vibe/skills")]) is expected


def test_watches_existing_skill_dirs_and_the_parents_that_could_grow_one(
    tmp_path: Path,
) -> None:
    (tmp_path / ".vibe" / "skills").mkdir(parents=True)

    recursive, flat, _awaited = skill_watch_roots(_trusted(tmp_path))

    assert recursive == [(tmp_path / ".vibe" / "skills").resolve()]
    assert tmp_path.resolve() in flat
    assert (tmp_path / ".vibe").resolve() in flat


def test_watches_the_parent_of_a_configured_skill_path_not_created_yet(
    tmp_path: Path,
) -> None:
    configured = tmp_path / "team" / "skills"
    configured.parent.mkdir()

    roots = skill_watch_roots(HarnessFilesManager(sources=()), configured=[configured])

    assert roots.recursive == []
    assert roots.polled == [configured.parent.resolve()]
    assert roots.awaited == [configured.resolve()]
    assert is_skill_change(str(configured.resolve()), [], roots.awaited)


def test_a_configured_skill_path_symlink_is_watched_at_its_current_target(
    tmp_path: Path,
) -> None:
    link = tmp_path / "team-skills"
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    files = HarnessFilesManager(sources=())

    before = skill_watch_roots(files, configured=[link])
    link.symlink_to(first)
    created = skill_watch_roots(files, configured=[link])
    link.unlink()
    link.symlink_to(second)
    retargeted = skill_watch_roots(files, configured=[link])

    assert before.awaited == [tmp_path.resolve() / "team-skills"]
    assert created.recursive == [first.resolve()]
    assert retargeted.recursive == [second.resolve()]


def test_an_untrusted_project_is_not_watched(tmp_path: Path) -> None:
    (tmp_path / ".vibe" / "skills").mkdir(parents=True)

    recursive, flat, _awaited = skill_watch_roots(
        HarnessFilesManager(sources=("project",)).for_session(tmp_path)
    )

    assert recursive == []
    assert flat == []


def _skilled_project(root: Path) -> HarnessFilesManager:
    (root / ".vibe" / "skills").mkdir(parents=True)
    return _trusted(root)


def _write_skill(skills: Path) -> None:
    skill = skills / "review" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text("---\nname: review\ndescription: x\n---\n", encoding="utf-8")


@contextlib.asynccontextmanager
async def _shared_watch() -> AsyncIterator[SharedSkillWatch]:
    watch = SharedSkillWatch(debounce_ms=50, poll_s=0.1, idle_poll_s=0.1)
    try:
        yield watch
    finally:
        await watch.close()


def _subscribe(
    watch: SharedSkillWatch, roots: Callable[[], SkillWatchRoots]
) -> tuple[AsyncGenerator[None], asyncio.Future[None]]:
    changes = watch.changes(roots)
    return changes, asyncio.ensure_future(anext(changes))


async def _until_watching(watch: SharedSkillWatch, *folders: Path) -> None:
    wanted = {folder.resolve() for folder in folders}
    async with asyncio.timeout(10):
        while not wanted <= set(watch.watching):
            await asyncio.sleep(0.02)


async def _stop(changes: AsyncGenerator[None], pending: asyncio.Future[None]) -> None:
    pending.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await pending
    await changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_new_skill_file_yields_one_change(tmp_path: Path) -> None:
    """Prepare a watched skills directory.

    Do write an unrelated file next to it, then a skill into it.

    Assert the watch reports the skill.
    """
    files = _skilled_project(tmp_path)
    skills = tmp_path / ".vibe" / "skills"
    async with _shared_watch() as watch:
        changes, first = _subscribe(watch, lambda: skill_watch_roots(files))
        await _until_watching(watch, skills)

        (tmp_path / "README.md").write_text("unrelated", encoding="utf-8")
        _write_skill(skills)

        await asyncio.wait_for(first, timeout=10)
        await changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_watch_with_nothing_to_watch_waits_for_a_folder(tmp_path: Path) -> None:
    """Prepare a session whose skill folders do not exist yet.

    Do create the project's `.vibe/skills`, then write a skill into it.

    Assert the watch picks the folder up and reports the skill, rather than
    ending for good because there was nothing to watch at first.
    """
    project = tmp_path / "project"
    files = _trusted(project)
    skills = project / ".vibe" / "skills"
    async with _shared_watch() as watch:
        changes, first = _subscribe(watch, lambda: skill_watch_roots(files))
        await asyncio.sleep(0.3)
        assert not first.done()

        skills.mkdir(parents=True)
        await asyncio.wait_for(first, timeout=10)
        second = asyncio.ensure_future(anext(changes))
        await _until_watching(watch, skills)
        _write_skill(skills)

        await asyncio.wait_for(second, timeout=10)
        await changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_configured_skill_path_created_later_is_picked_up(
    tmp_path: Path,
) -> None:
    """Prepare a configured skill path whose folder does not exist yet.

    Do create the folder, then write a skill into it.

    Assert the watch reports both instead of waiting for another change.
    """
    configured = tmp_path / "team" / "skills"
    configured.parent.mkdir()
    files = HarnessFilesManager(sources=())
    async with _shared_watch() as watch:
        changes, first = _subscribe(
            watch, lambda: skill_watch_roots(files, configured=[configured])
        )
        await asyncio.sleep(0.3)

        configured.mkdir()

        await asyncio.wait_for(first, timeout=10)
        second = asyncio.ensure_future(anext(changes))
        await _until_watching(watch, configured)
        _write_skill(configured)

        await asyncio.wait_for(second, timeout=10)
        await changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_many_sessions_leave_the_worker_threads_free(tmp_path: Path) -> None:
    """Prepare 30 sessions, each with its own watched skills folder.

    Do ask anyio for a worker thread while they all watch.

    Assert the watches share one thread, so the call runs at once instead of
    waiting for a watch to give its thread back.
    """
    projects = [tmp_path / f"p{index}" for index in range(30)]
    async with _shared_watch() as watch:
        watches = [
            _subscribe(
                watch, functools.partial(skill_watch_roots, _skilled_project(project))
            )
            for project in projects
        ]
        await _until_watching(watch, *(p / ".vibe" / "skills" for p in projects))
        limiter = anyio.to_thread.current_default_thread_limiter()

        started = time.monotonic()
        await anyio.to_thread.run_sync(lambda: None)

        assert time.monotonic() - started < 1
        assert limiter.borrowed_tokens <= 1
        for changes, first in watches:
            await _stop(changes, first)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_no_os_watch_covers_a_folder_that_only_could_grow_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prepare a session whose project has a skills folder.

    Do start its watch.

    Assert the OS watch covers only the skills folder, never the project root
    or its `.vibe`: on macOS a flat watch still receives every event below it.
    """
    watched: list[tuple[tuple[Path, ...], bool]] = []
    real_awatch = watchfiles.awatch

    def recording_awatch(*paths: Path, **kwargs: object) -> object:
        watched.append((paths, bool(kwargs.get("recursive", True))))
        return real_awatch(*paths, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(watchfiles, "awatch", recording_awatch)
    files = _skilled_project(tmp_path)
    skills = tmp_path / ".vibe" / "skills"
    async with _shared_watch() as watch:
        changes, first = _subscribe(watch, lambda: skill_watch_roots(files))
        await _until_watching(watch, skills)

        assert watched
        assert all(recursive for _paths, recursive in watched)
        assert {path for paths, _ in watched for path in paths} == {skills.resolve()}
        await _stop(changes, first)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_skills_manifest_edit_yields_a_change(tmp_path: Path) -> None:
    """Prepare a watched project with a `.vibe/skills` folder.

    Do write the project's `.vibe/skills.toml`.

    Assert the watch reports it, though no OS watch covers `.vibe` itself.
    """
    files = _skilled_project(tmp_path)
    async with _shared_watch() as watch:
        changes, first = _subscribe(watch, lambda: skill_watch_roots(files))
        await _until_watching(watch, tmp_path / ".vibe" / "skills")

        (tmp_path / ".vibe" / "skills.toml").write_text("[skills]\n", encoding="utf-8")

        await asyncio.wait_for(first, timeout=10)
        await changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_change_reaches_only_the_session_that_watches_it(
    tmp_path: Path,
) -> None:
    """Prepare two sessions in two projects, watched together.

    Do write a skill into the first project, then into the second.

    Assert each write reaches only the session of its project.
    """
    first_files = _skilled_project(tmp_path / "a")
    second_files = _skilled_project(tmp_path / "b")
    first_skills = tmp_path / "a" / ".vibe" / "skills"
    second_skills = tmp_path / "b" / ".vibe" / "skills"
    async with _shared_watch() as watch:
        first_changes, first = _subscribe(watch, lambda: skill_watch_roots(first_files))
        second_changes, second = _subscribe(
            watch, lambda: skill_watch_roots(second_files)
        )
        await _until_watching(watch, first_skills, second_skills)

        _write_skill(first_skills)
        await asyncio.wait_for(first, timeout=10)
        await asyncio.sleep(0.5)
        assert not second.done()

        _write_skill(second_skills)
        await asyncio.wait_for(second, timeout=10)
        await first_changes.aclose()
        await second_changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_manifest_edit_while_the_session_reloads_is_not_lost(
    tmp_path: Path,
) -> None:
    """Prepare a watched project whose `.vibe/skills.toml` was just edited.

    Do edit it again while the session handles the first change.

    Assert the second edit yields a change too.
    """
    files = _skilled_project(tmp_path)
    manifest = tmp_path / ".vibe" / "skills.toml"
    async with _shared_watch() as watch:
        changes, first = _subscribe(watch, lambda: skill_watch_roots(files))
        await _until_watching(watch, tmp_path / ".vibe" / "skills")
        manifest.write_text("[skills]\n", encoding="utf-8")
        await asyncio.wait_for(first, timeout=10)

        manifest.write_text("[skills]\nreview = '1'\n", encoding="utf-8")

        await asyncio.wait_for(anext(changes), timeout=10)
        await changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_replaced_skills_folder_is_watched_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prepare a watched project whose OS watch reports nothing, as inotify
    does once the folder it watches is replaced.

    Do replace the `.vibe/skills` folder with a new, empty one.

    Assert the session hears of it and the OS watch is started again on the
    new folder.
    """
    started: list[tuple[Path, ...]] = []

    async def silent_awatch(
        *paths: Path, stop_event: asyncio.Event, **_kwargs: object
    ) -> AsyncGenerator[set[tuple[watchfiles.Change, str]]]:
        started.append(paths)
        while not stop_event.is_set():
            await asyncio.sleep(0.05)
            yield set()

    monkeypatch.setattr(watchfiles, "awatch", silent_awatch)
    files = _skilled_project(tmp_path)
    skills = tmp_path / ".vibe" / "skills"
    async with _shared_watch() as watch:
        changes, first = _subscribe(watch, lambda: skill_watch_roots(files))
        await _until_watching(watch, skills)
        starts = len(started)

        skills.rename(tmp_path / "old-skills")
        skills.mkdir()

        await asyncio.wait_for(first, timeout=10)
        async with asyncio.timeout(10):
            while len(started) == starts:
                await asyncio.sleep(0.05)
        await changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_manifest_edit_keeps_the_os_watch_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prepare two watched projects sharing the OS watch.

    Do edit the first project's `.vibe/skills.toml`.

    Assert its session hears of it, and the OS watch is not restarted: a
    restart would drop the other session's events while it lasts.
    """
    started = 0
    real_awatch = watchfiles.awatch

    def counting_awatch(*paths: Path, **kwargs: object) -> object:
        nonlocal started
        started += 1
        return real_awatch(*paths, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(watchfiles, "awatch", counting_awatch)
    first_files = _skilled_project(tmp_path / "a")
    second_files = _skilled_project(tmp_path / "b")
    async with _shared_watch() as watch:
        first_changes, first = _subscribe(watch, lambda: skill_watch_roots(first_files))
        second_changes, second = _subscribe(
            watch, lambda: skill_watch_roots(second_files)
        )
        await _until_watching(
            watch,
            tmp_path / "a" / ".vibe" / "skills",
            tmp_path / "b" / ".vibe" / "skills",
        )
        starts = started

        (tmp_path / "a" / ".vibe" / "skills.toml").write_text(
            "[skills]\n", encoding="utf-8"
        )
        await asyncio.wait_for(first, timeout=10)
        await asyncio.sleep(0.5)

        assert started == starts
        await first_changes.aclose()
        await _stop(second_changes, second)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_deleted_skills_folder_leaves_the_other_sessions_watched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prepare two watched projects sharing an OS watch that refuses a missing
    folder, as inotify does.

    Do delete the first project's `.vibe/skills`, then write a skill into the
    second project.

    Assert the second session still hears of it: the shared watch must not
    fail on the folder that is gone.
    """
    real_awatch = watchfiles.awatch

    def strict_awatch(*paths: Path, **kwargs: object) -> object:
        missing = [path for path in paths if not path.exists()]
        if missing:
            raise FileNotFoundError(missing[0])
        return real_awatch(*paths, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(watchfiles, "awatch", strict_awatch)
    first_files = _skilled_project(tmp_path / "a")
    second_files = _skilled_project(tmp_path / "b")
    first_skills = tmp_path / "a" / ".vibe" / "skills"
    second_skills = tmp_path / "b" / ".vibe" / "skills"
    async with _shared_watch() as watch:
        first_changes, first = _subscribe(watch, lambda: skill_watch_roots(first_files))
        second_changes, second = _subscribe(
            watch, lambda: skill_watch_roots(second_files)
        )
        await _until_watching(watch, first_skills, second_skills)

        first_skills.rmdir()
        async with asyncio.timeout(10):
            while watch.watching != (second_skills.resolve(),):
                await asyncio.sleep(0.02)
        _write_skill(second_skills)

        await asyncio.wait_for(second, timeout=10)
        await _stop(first_changes, first)
        await second_changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_failed_os_watch_is_retried_without_failing_the_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prepare a watched project whose first OS watch fails to start.

    Do write a skill once the watch has had time to retry.

    Assert the session hears of the skill and never sees the failure.
    """
    attempts = 0
    real_awatch = watchfiles.awatch

    def flaky_awatch(*paths: Path, **kwargs: object) -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("too many open files")
        return real_awatch(*paths, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(watchfiles, "awatch", flaky_awatch)
    files = _skilled_project(tmp_path)
    skills = tmp_path / ".vibe" / "skills"
    async with _shared_watch() as watch:
        changes, first = _subscribe(watch, lambda: skill_watch_roots(files))
        async with asyncio.timeout(10):
            while attempts < 2:
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)

        _write_skill(skills)

        await asyncio.wait_for(first, timeout=10)
        await changes.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_new_folder_restarts_the_os_watch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prepare one watched project.

    Do open a second session in a project with its own skills folder.

    Assert the OS watch is started once for the new set of folders, not first
    started already stopped and then again.
    """
    started: list[tuple[Path, ...]] = []
    real_awatch = watchfiles.awatch

    def recording_awatch(*paths: Path, **kwargs: object) -> object:
        started.append(paths)
        return real_awatch(*paths, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(watchfiles, "awatch", recording_awatch)
    first_files = _skilled_project(tmp_path / "a")
    second_files = _skilled_project(tmp_path / "b")
    first_skills = tmp_path / "a" / ".vibe" / "skills"
    second_skills = tmp_path / "b" / ".vibe" / "skills"
    async with _shared_watch() as watch:
        first_changes, first = _subscribe(watch, lambda: skill_watch_roots(first_files))
        await _until_watching(watch, first_skills)
        starts = len(started)

        second_changes, second = _subscribe(
            watch, lambda: skill_watch_roots(second_files)
        )
        await _until_watching(watch, first_skills, second_skills)
        await asyncio.sleep(0.3)

        assert len(started) == starts + 1
        await _stop(first_changes, first)
        await _stop(second_changes, second)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_reread_follows_new_roots_off_the_loop_without_a_change(
    tmp_path: Path,
) -> None:
    """Prepare a watched session whose skill folders are about to change, as a
    derivation that adds a ``skill_paths`` folder does.

    Do ask the watch to read the session's roots again.

    Assert the roots are read in a thread and the new folder is watched, with
    no change reported: the derivation already took the folder in.
    """
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    configured = [first]
    on_loop: list[bool] = []

    def roots() -> SkillWatchRoots:
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return skill_watch_roots(HarnessFilesManager(sources=()), configured)

    async with _shared_watch() as watch:
        changes, pending = _subscribe(watch, roots)
        await _until_watching(watch, first)
        configured.append(second)

        assert watch.reread(roots)
        await _until_watching(watch, first, second)

        assert not pending.done()
        assert on_loop and not any(on_loop)
        await _stop(changes, pending)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_failed_reread_fails_the_subscription(tmp_path: Path) -> None:
    """Prepare a watched session whose next read of its roots fails.

    Do ask the watch to read the roots again.

    Assert the subscription fails, so its session starts a fresh watch.
    """
    skills = tmp_path / "skills"
    skills.mkdir()
    reads = 0

    def roots() -> SkillWatchRoots:
        nonlocal reads
        reads += 1
        if reads > 1:
            raise OSError("too many open files")
        return skill_watch_roots(HarnessFilesManager(sources=()), [skills])

    async with _shared_watch() as watch:
        changes, pending = _subscribe(watch, roots)
        await _until_watching(watch, skills)

        assert watch.reread(roots)

        # A late OS event for the folder made above can come first.
        with pytest.raises(RuntimeError, match="skill folder watch failed"):
            async with asyncio.timeout(10):
                await pending
                while True:
                    await anext(changes)
        await changes.aclose()


@pytest.mark.asyncio
async def test_a_reread_of_a_session_not_watched_asks_for_a_new_watch() -> None:
    async with _shared_watch() as watch:
        assert not watch.reread(lambda: SkillWatchRoots([], [], []))


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_slow_earlier_read_does_not_overwrite_a_later_one(
    tmp_path: Path,
) -> None:
    """Prepare a session whose roots are read twice at once: an idle poll's
    read that is slow, then a re-read after a derivation changed the roots.

    Do let the later read finish first.

    Assert the session keeps the later read's roots.
    """
    from vibe.app_server._skill_watch import _Watcher

    earlier = SkillWatchRoots([tmp_path / "earlier"], [], [])
    later = SkillWatchRoots([tmp_path / "later"], [], [])
    first_started = threading.Event()
    release_first = threading.Event()
    reads = 0

    def roots() -> SkillWatchRoots:
        nonlocal reads
        reads += 1
        if reads == 1:
            first_started.set()
            release_first.wait(timeout=5)
            return earlier
        return later

    watcher = _Watcher(roots)
    async with _shared_watch() as watch:
        slow = asyncio.create_task(watch._read(watcher))
        await asyncio.to_thread(first_started.wait, 5)

        await watch._read(watcher)
        release_first.set()
        await slow

    assert watcher.roots == later
