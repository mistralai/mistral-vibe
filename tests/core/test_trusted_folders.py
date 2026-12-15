from __future__ import annotations

import errno
import os
from pathlib import Path
import stat
import threading
import time
import tomllib
from typing import Any
from unittest.mock import patch

import pytest
import tomli_w

from vibe.core import trusted_folders as trusted_folders_module
from vibe.core.paths import AGENTS_MD_FILENAME, SCRATCH_DIR, TRUSTED_FOLDERS_FILE
from vibe.core.trusted_folders import (
    TrustedFoldersManager,
    TrustFileError,
    WorkspaceTrustStatus,
    find_git_repo_ancestor,
    find_repo_trustable_files_for_cwd,
    find_trustable_files,
    find_untrusted_config_dirs,
    has_agents_md_file,
)
from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock


def _leftover_temp_files() -> list[Path]:
    folder = TRUSTED_FOLDERS_FILE.path.parent
    return [p for p in folder.glob(".trusted_folders.toml.*") if p.suffix != ".lock"]


class TestTrustedFoldersManager:
    def test_initializes_with_empty_lists_when_file_does_not_exist(
        self, tmp_path: Path
    ) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path
        assert not trusted_file.is_file()

        manager = TrustedFoldersManager()
        assert manager.is_trusted(tmp_path) is None
        assert trusted_file.is_file()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_creates_owner_only_trust_store(self, tmp_path: Path) -> None:
        """The trust store is a security-decision record, so it lands owner-only."""
        trusted_file = TRUSTED_FOLDERS_FILE.path
        trusted_file.unlink(missing_ok=True)

        TrustedFoldersManager()

        assert stat.S_IMODE(trusted_file.stat().st_mode) & 0o077 == 0

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_keeps_existing_file_mode(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path
        trusted_file.parent.mkdir(parents=True, exist_ok=True)
        trusted_file.write_text("trusted = []\n", encoding="utf-8")
        trusted_file.chmod(0o644)

        TrustedFoldersManager().add_trusted(tmp_path)

        assert stat.S_IMODE(trusted_file.stat().st_mode) == 0o644

    def test_loads_existing_file(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path

        data = {"trusted": [str(tmp_path.resolve())], "untrusted": []}
        with trusted_file.open("wb") as f:
            tomli_w.dump(data, f)

        manager = TrustedFoldersManager()

        assert manager.is_trusted(tmp_path) is True

    @pytest.mark.parametrize(
        "content",
        [b"trusted = [", b"\xff\xfe not utf-8", b'trusted = "/"', b"trusted = 1"],
    )
    def test_an_unreadable_file_is_ignored_and_kept(
        self, tmp_path: Path, content: bytes
    ) -> None:
        """Vibe starts with no decision rather than lose or misread the user's."""
        trusted_file = TRUSTED_FOLDERS_FILE.path
        trusted_file.write_bytes(content)

        manager = TrustedFoldersManager()

        assert manager.is_trusted(tmp_path) is None
        assert manager.is_trusted(Path("/")) is None
        assert trusted_file.read_bytes() == content

    @pytest.mark.skipif(
        os.name == "nt" or os.geteuid() == 0, reason="POSIX file modes, not as root"
    )
    def test_a_file_vibe_cannot_open_is_kept(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path
        trusted_file.write_text('trusted = ["/x/proj"]\n', encoding="utf-8")
        trusted_file.chmod(0)
        try:
            TrustedFoldersManager().add_untrusted(tmp_path)
        finally:
            trusted_file.chmod(0o600)

        assert trusted_file.read_text(encoding="utf-8") == 'trusted = ["/x/proj"]\n'

    def test_normalizes_paths_to_absolute(
        self, tmp_working_directory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = TrustedFoldersManager()

        manager.add_trusted(Path("."))
        assert manager.is_trusted(tmp_working_directory) is True
        assert manager.is_trusted(Path(".")) is True

    def test_expands_user_home_in_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        manager = TrustedFoldersManager()

        manager.add_trusted(Path("~/test"))
        assert manager.is_trusted(tmp_path / "test") is True

    def test_is_trusted_returns_false_for_untrusted_path(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_untrusted(tmp_path)

        assert manager.is_trusted(tmp_path) is False

    def test_is_trusted_returns_none_for_unknown_path(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()

        assert manager.is_trusted(tmp_path) is None

    def test_add_trusted_adds_path_to_trusted_list(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)

        assert manager.is_trusted(tmp_path) is True
        with trusted_file.open("rb") as f:
            data = tomllib.load(f)
        assert str(tmp_path.resolve()) in data["trusted"]

    def test_add_trusted_removes_path_from_untrusted(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path
        manager = TrustedFoldersManager()

        manager.add_untrusted(tmp_path)
        assert manager.is_trusted(tmp_path) is False

        manager.add_trusted(tmp_path)
        assert manager.is_trusted(tmp_path) is True

        with trusted_file.open("rb") as f:
            data = tomllib.load(f)
        assert str(tmp_path.resolve()) not in data["untrusted"]
        assert str(tmp_path.resolve()) in data["trusted"]

    def test_add_trusted_idempotent(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path

        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        manager.add_trusted(tmp_path)
        manager.add_trusted(tmp_path)

        assert manager.is_trusted(tmp_path) is True
        with trusted_file.open("rb") as f:
            data = tomllib.load(f)
        assert data["trusted"].count(str(tmp_path.resolve())) == 1

    def test_add_untrusted_adds_path_to_untrusted_list(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path
        manager = TrustedFoldersManager()
        manager.add_untrusted(tmp_path)

        assert manager.is_trusted(tmp_path) is False
        with trusted_file.open("rb") as f:
            data = tomllib.load(f)
        assert str(tmp_path.resolve()) in data["untrusted"]

    def test_add_untrusted_removes_path_from_trusted(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path
        manager = TrustedFoldersManager()

        manager.add_trusted(tmp_path)
        assert manager.is_trusted(tmp_path) is True

        manager.add_untrusted(tmp_path)
        assert manager.is_trusted(tmp_path) is False

        with trusted_file.open("rb") as f:
            data = tomllib.load(f)
        assert str(tmp_path.resolve()) not in data["trusted"]
        assert str(tmp_path.resolve()) in data["untrusted"]

    def test_add_untrusted_idempotent(self, tmp_path: Path) -> None:
        trusted_file = TRUSTED_FOLDERS_FILE.path

        manager = TrustedFoldersManager()
        manager.add_untrusted(tmp_path)
        manager.add_untrusted(tmp_path)
        manager.add_untrusted(tmp_path)

        assert manager.is_trusted(tmp_path) is False
        with trusted_file.open("rb") as f:
            data = tomllib.load(f)
        assert data["untrusted"].count(str(tmp_path.resolve())) == 1

    def test_persistence_across_instances(self, tmp_path: Path) -> None:
        manager1 = TrustedFoldersManager()
        manager1.add_trusted(tmp_path)

        manager2 = TrustedFoldersManager()
        assert manager2.is_trusted(tmp_path) is True

    def test_handles_multiple_paths(self, tmp_path: Path) -> None:
        trusted1 = tmp_path / "trusted1"
        trusted2 = tmp_path / "trusted2"
        untrusted1 = tmp_path / "untrusted1"
        untrusted2 = tmp_path / "untrusted2"
        for p in [trusted1, trusted2, untrusted1, untrusted2]:
            p.mkdir()

        manager = TrustedFoldersManager()
        manager.add_trusted(trusted1)
        manager.add_trusted(trusted2)
        manager.add_untrusted(untrusted1)
        manager.add_untrusted(untrusted2)

        assert manager.is_trusted(trusted1) is True
        assert manager.is_trusted(trusted2) is True
        assert manager.is_trusted(untrusted1) is False
        assert manager.is_trusted(untrusted2) is False

    def test_handles_switching_between_trusted_and_untrusted(
        self, tmp_path: Path
    ) -> None:
        manager = TrustedFoldersManager()

        manager.add_trusted(tmp_path)
        assert manager.is_trusted(tmp_path) is True

        manager.add_untrusted(tmp_path)
        assert manager.is_trusted(tmp_path) is False

        manager.add_trusted(tmp_path)
        assert manager.is_trusted(tmp_path) is True

    def test_handles_missing_file_during_save(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()

        def mock_open(*args, **kwargs):
            raise OSError("Permission denied")

        with patch("pathlib.Path.open", side_effect=mock_open):
            manager.add_trusted(tmp_path)

        assert manager.is_trusted(tmp_path) is True

    def test_edit_moves_and_forgets_stored_entries(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path / "a")
        manager.add_untrusted(tmp_path / "b")
        a, b = str((tmp_path / "a").resolve()), str((tmp_path / "b").resolve())

        manager.edit(a, False)
        manager.edit(b, None)

        assert TrustedFoldersManager().persisted_decisions() == {
            "trusted": [],
            "untrusted": [a],
        }

    def test_edit_never_writes_back_an_entry_another_process_forgot(
        self, tmp_path: Path
    ) -> None:
        """The check that an entry is stored and the write happen on the same file."""
        TrustedFoldersManager().add_trusted(tmp_path / "a")
        entry = str((tmp_path / "a").resolve())
        editor = TrustedFoldersManager.read_file()
        TrustedFoldersManager.read_file().edit(entry, None)

        assert editor.edit(entry, False) is False
        assert TrustedFoldersManager().persisted_decisions() == {
            "trusted": [],
            "untrusted": [],
        }

    def test_edit_leaves_the_manager_holding_the_file_as_written(
        self, tmp_path: Path
    ) -> None:
        TrustedFoldersManager().add_trusted(tmp_path / "a")
        editor = TrustedFoldersManager.read_file()
        TrustedFoldersManager().add_untrusted(tmp_path / "b")

        editor.edit(str((tmp_path / "a").resolve()), None)

        assert editor.persisted_decisions() == {
            "trusted": [],
            "untrusted": [str((tmp_path / "b").resolve())],
        }

    def test_a_later_write_keeps_what_another_manager_wrote(
        self, tmp_path: Path
    ) -> None:
        """A long-lived manager answering the trust prompt never undoes an edit."""
        stale = TrustedFoldersManager()
        editor = TrustedFoldersManager.read_file()
        editor.trust(tmp_path / "x")
        editor.edit(str((tmp_path / "x").resolve()), False)

        stale.add_trusted(tmp_path / "y")

        assert TrustedFoldersManager().persisted_decisions() == {
            "trusted": [str((tmp_path / "y").resolve())],
            "untrusted": [str((tmp_path / "x").resolve())],
        }

    def test_edit_raises_when_the_file_cannot_be_written(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager.read_file()

        with (
            patch("vibe.core.trusted_folders.os.replace", side_effect=OSError("ro")),
            pytest.raises(OSError, match="ro"),
        ):
            manager.trust(tmp_path)

        assert TrustedFoldersManager().persisted_decisions()["trusted"] == []
        assert _leftover_temp_files() == []

    @pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
    def test_a_symlinked_trust_file_is_written_through_its_link(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "dotfiles" / "trusted_folders.toml"
        target.parent.mkdir()
        target.write_text("trusted = []\n", encoding="utf-8")
        TRUSTED_FOLDERS_FILE.path.unlink(missing_ok=True)
        TRUSTED_FOLDERS_FILE.path.symlink_to(target)

        TrustedFoldersManager.read_file().trust(tmp_path)

        assert TRUSTED_FOLDERS_FILE.path.is_symlink()
        assert str(tmp_path.resolve()) in target.read_text(encoding="utf-8")

    def test_read_file_edits_reach_running_managers_through_the_file(
        self, tmp_path: Path
    ) -> None:
        session = TrustedFoldersManager().for_session()
        TrustedFoldersManager().add_trusted(tmp_path / "a")

        edited = TrustedFoldersManager.read_file()
        edited.add_untrusted(tmp_path / "b")

        assert edited.is_trusted(tmp_path / "a") is True
        assert session.is_trusted(tmp_path / "a") is True
        assert session.is_trusted(tmp_path / "b") is False

    def test_a_revocation_written_by_another_process_reaches_a_running_session(
        self, tmp_path: Path
    ) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        session = manager.for_session()
        assert session.is_trusted(tmp_path) is True

        TRUSTED_FOLDERS_FILE.path.write_text(
            f"trusted = []\nuntrusted = [{str(tmp_path.resolve())!r}]\n",
            encoding="utf-8",
        )

        assert session.is_trusted(tmp_path) is False
        assert manager.trust_status(tmp_path) is WorkspaceTrustStatus.UNTRUSTED

    def test_a_check_walks_one_version_of_the_file_while_another_thread_rereads_it(
        self, tmp_path: Path
    ) -> None:
        """*Prepare*: The file untrusts ``proj``; a session copy shares the
            manager's decisions.
        *Do*: Ask about ``proj/sub``; between its ``proj/sub`` step and its
            ``proj`` step, the file becomes ``trusted=[proj],
            untrusted=[proj/sub]`` and the session copy reads it, as a check
            on another thread would.
        *Assert*: ``proj/sub`` is untrusted, as both versions of the file say,
            and the next check sees the new version.
        """
        # Prepare
        proj = tmp_path.resolve() / "proj"
        sub = proj / "sub"
        manager = TrustedFoldersManager()
        manager.add_untrusted(proj)
        other_thread = manager.for_session()
        rereads: list[Path] = []

        def reread_mid_walk() -> None:
            TRUSTED_FOLDERS_FILE.path.write_text(
                f"trusted = [{str(proj)!r}]\nuntrusted = [{str(sub)!r}]\n",
                encoding="utf-8",
            )
            assert other_thread.is_explicitly_untrusted(sub) is True
            rereads.append(sub)

        class RereadAfterFirstStep(type(sub)):
            @property
            def parent(self) -> Path:
                if not rereads:
                    reread_mid_walk()
                return super().parent

        # Do
        trusted = manager.is_trusted(RereadAfterFirstStep(sub), resolved=True)

        # Assert
        assert rereads == [sub]
        assert trusted is False
        assert manager.find_trust_root(proj / "other") == proj

    def test_a_reread_that_failed_is_tried_again_at_the_next_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        session = manager.for_session()
        TRUSTED_FOLDERS_FILE.path.write_text(
            f"trusted = []\nuntrusted = [{str(tmp_path.resolve())!r}]\n",
            encoding="utf-8",
        )
        real_read_lists = trusted_folders_module._read_lists

        def sharing_violation(path: Path) -> tuple[list[str], list[str]]:
            raise PermissionError(errno.EACCES, "held by another process")

        monkeypatch.setattr("vibe.core.trusted_folders._read_lists", sharing_violation)
        assert session.is_trusted(tmp_path) is True

        monkeypatch.setattr("vibe.core.trusted_folders._read_lists", real_read_lists)
        assert session.is_trusted(tmp_path) is False

    def test_on_windows_a_reread_takes_a_free_lock_without_waiting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "vibe.core.trusted_folders._READERS_KEEP_OUT_OF_SWAPS", True
        )
        waits: list[float | None] = []
        real_locked = trusted_folders_module._locked

        def locked(path: Path, *, wait_seconds: float | None = None):
            waits.append(wait_seconds)
            return real_locked(path, wait_seconds=wait_seconds)

        session = TrustedFoldersManager().for_session()
        TrustedFoldersManager().add_trusted(tmp_path)
        monkeypatch.setattr("vibe.core.trusted_folders._locked", locked)

        assert session.is_trusted(tmp_path) is True
        assert waits == [0]

    def test_on_windows_a_reread_reads_past_a_held_lock_without_waiting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "vibe.core.trusted_folders._READERS_KEEP_OUT_OF_SWAPS", True
        )
        session = TrustedFoldersManager().for_session()
        TrustedFoldersManager().add_trusted(tmp_path)
        lock = TRUSTED_FOLDERS_FILE.path.resolve().with_name(
            ".trusted_folders.toml.lock"
        )

        with lock.open("a+b") as handle:
            acquire_file_lock(handle, blocking=True)
            try:
                started = time.monotonic()
                trusted = session.is_trusted(tmp_path)
                waited = time.monotonic() - started
            finally:
                release_file_lock(handle)

        assert trusted is True
        assert waited < 1.0, "a trust check never waits for the lock"

    def test_a_check_during_an_answer_never_loses_another_process_s_decision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: Saving the trust prompt's answer fails.
        *Do*: Answer "trust ``answered``". Between the answer's read of the
            decisions and its storing them, another process untrusts
            ``declined`` and a check on another thread reads the changed file.
        *Assert*: The other process's decision and the answer are both still
            seen afterwards.
        """
        # Prepare
        answered, declined = tmp_path / "answered", tmp_path / "declined"
        manager = TrustedFoldersManager()
        check = threading.Thread(target=manager.is_trusted, args=(tmp_path,))
        real_move = trusted_folders_module._move
        write_as_another_process = trusted_folders_module._write_lists

        def move_while_another_process_writes_and_a_check_runs(*args: Any) -> None:
            if check.ident is None:
                write_as_another_process(
                    TRUSTED_FOLDERS_FILE.path, [], [str(declined.resolve())]
                )
                check.start()
                check.join(timeout=0.2)
            real_move(*args)

        def save_fails(*_: object) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(
            "vibe.core.trusted_folders._move",
            move_while_another_process_writes_and_a_check_runs,
        )
        monkeypatch.setattr("vibe.core.trusted_folders._write_lists", save_fails)

        # Do
        manager.add_trusted(answered)
        check.join()

        # Assert
        assert manager.is_explicitly_untrusted(declined) is True
        assert manager.is_trusted(answered) is True

    def test_an_answer_whose_save_fails_survives_a_check_during_the_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: Saving the trust prompt's answer fails.
        *Do*: Answer "trust ``answered``". While the answer waits for the
            trust file's lock, another process untrusts ``declined``; while
            the answer is being saved, a check on another thread reads the
            changed file.
        *Assert*: The answer is still held in memory, next to the other
            process's decision.
        """
        # Prepare
        answered, declined = tmp_path / "answered", tmp_path / "declined"
        manager = TrustedFoldersManager()
        check = threading.Thread(target=manager.is_trusted, args=(tmp_path,))
        write_as_another_process = trusted_folders_module._write_lists
        real_locked = trusted_folders_module._locked

        def locked_after_another_process_writes(
            path: Path, *, wait_seconds: float | None = None
        ):
            # At the answer's wait for the lock, before the check starts during
            # the save. Checks on Windows take the lock without waiting.
            if wait_seconds is None and check.ident is None:
                write_as_another_process(
                    TRUSTED_FOLDERS_FILE.path, [], [str(declined.resolve())]
                )
            return real_locked(path, wait_seconds=wait_seconds)

        def a_check_then_the_save_fails(*_: object) -> None:
            check.start()
            check.join()
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(
            "vibe.core.trusted_folders._locked", locked_after_another_process_writes
        )
        monkeypatch.setattr(
            "vibe.core.trusted_folders._write_lists", a_check_then_the_save_fails
        )

        # Do
        manager.add_trusted(answered)

        # Assert
        assert manager.is_trusted(answered) is True
        assert manager.is_explicitly_untrusted(declined) is True

    def test_an_answer_whose_save_failed_survives_a_later_check_on_another_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: After the manager loaded, another process untrusts
            ``declined``. Saving the trust prompt's answer fails.
        *Do*: Answer "trust ``answered``", then check on another thread, as
            ``asyncio.to_thread`` does.
        *Assert*: The check keeps the answer, next to the other process's
            decision: the answer was held over the file as it was then.
        """
        # Prepare
        answered, declined = tmp_path / "answered", tmp_path / "declined"
        manager = TrustedFoldersManager()
        TrustedFoldersManager().add_untrusted(declined)

        def save_fails(*_: object) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr("vibe.core.trusted_folders._write_lists", save_fails)
        manager.add_trusted(answered)
        seen: list[bool | None] = []

        # Do
        check = threading.Thread(
            target=lambda: seen.append(manager.is_trusted(answered))
        )
        check.start()
        check.join()

        # Assert
        assert seen == [True]
        assert manager.is_explicitly_untrusted(declined) is True

    def test_an_answer_during_a_check_of_a_broken_file_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Prepare*: The trust file becomes invalid TOML after the manager
            loaded.
        *Do*: A check finds the broken file. While it records that, the trust
            prompt answers "trust ``answered``" on another thread; its save
            fails on the broken file.
        *Assert*: The answer is kept in memory, as the prompt promises for an
            answer it could not save.
        """
        # Prepare
        answered = tmp_path / "answered"
        manager = TrustedFoldersManager()
        TRUSTED_FOLDERS_FILE.path.write_text("trusted = [", encoding="utf-8")
        answer = threading.Thread(target=manager.add_trusted, args=(answered,))
        decisions = trusted_folders_module._Decisions
        real_replace = decisions._replace

        def replace_while_answering(self: Any, **changes: Any) -> Any:
            if answer.ident is None:
                answer.start()
                answer.join(timeout=0.2)
            return real_replace(self, **changes)

        monkeypatch.setattr(decisions, "_replace", replace_while_answering)

        # Do
        manager.is_trusted(tmp_path)
        answer.join()

        # Assert
        assert manager.is_trusted(answered) is True

    def test_a_session_grant_survives_a_change_of_the_file(
        self, tmp_path: Path
    ) -> None:
        session = TrustedFoldersManager().for_session()
        session.trust_for_session(tmp_path / "granted")

        TrustedFoldersManager().add_trusted(tmp_path / "other")

        assert session.is_trusted(tmp_path / "granted") is True
        assert session.is_trusted(tmp_path / "other") is True

    def test_decisions_from_another_process_never_read_the_file(
        self, tmp_path: Path
    ) -> None:
        copied = TrustedFoldersManager.from_decisions({
            "trusted": [str(tmp_path.resolve())],
            "untrusted": [],
        })

        TrustedFoldersManager().add_untrusted(tmp_path)

        assert copied.is_trusted(tmp_path) is True

    def test_handed_over_decisions_refuse_a_load_and_ignore_a_refresh(
        self, tmp_path: Path
    ) -> None:
        """*Prepare*: Decisions handed over from another process; the trust
            file then says the opposite.
        *Do*: Refresh them, as a check and ``persisted_decisions`` do, and
            load them.
        *Assert*: The refresh keeps the handed-over decisions, and the load
            refuses to read the file.
        """
        # Prepare
        handed = {"trusted": [str(tmp_path.resolve())], "untrusted": []}
        copied = TrustedFoldersManager.from_decisions(handed)
        TrustedFoldersManager().add_untrusted(tmp_path)

        # Do
        copied._decisions.refresh()
        after_refresh = copied.persisted_decisions()

        # Assert
        assert after_refresh == handed
        with pytest.raises(RuntimeError, match="never read the trust file"):
            copied._decisions.load()
        assert copied.persisted_decisions() == handed

    def test_read_file_raises_on_an_unreadable_file_and_keeps_it(self) -> None:
        TRUSTED_FOLDERS_FILE.path.write_text("trusted = [", encoding="utf-8")

        with pytest.raises(TrustFileError):
            TrustedFoldersManager.read_file()

        assert TRUSTED_FOLDERS_FILE.path.read_text(encoding="utf-8") == "trusted = ["

    @pytest.mark.parametrize(
        "content",
        [b"trusted = [", b"\xff\xfe not utf-8", b'trusted = "abc"', b"untrusted = [1]"],
    )
    def test_read_file_refuses_a_file_vibe_did_not_write(self, content: bytes) -> None:
        TRUSTED_FOLDERS_FILE.path.write_bytes(content)

        with pytest.raises(TrustFileError):
            TrustedFoldersManager.read_file()

    @pytest.mark.parametrize(
        "content",
        [b"trusted = [", b"\xff\xfe not utf-8", b'trusted = "abc"', b"untrusted = [1]"],
    )
    def test_a_stale_manager_never_overwrites_an_unreadable_file(
        self, tmp_path: Path, content: bytes
    ) -> None:
        """The trust prompt keeps its answer in memory rather than clobber the file."""
        stale = TrustedFoldersManager()
        stale.add_trusted(tmp_path / "a")
        TRUSTED_FOLDERS_FILE.path.write_bytes(content)

        stale.add_untrusted(tmp_path / "d")

        assert TRUSTED_FOLDERS_FILE.path.read_bytes() == content
        assert stale.is_trusted(tmp_path / "d") is False

    @pytest.mark.skipif(
        os.name == "nt" or os.geteuid() == 0, reason="POSIX file modes, not as root"
    )
    def test_a_lock_this_user_cannot_open_still_lets_it_read(
        self, tmp_path: Path
    ) -> None:
        """A lock left by a `sudo vibe` run must not hide the stored decisions."""
        TrustedFoldersManager().add_trusted(tmp_path)
        lock = TRUSTED_FOLDERS_FILE.path.resolve().with_name(
            ".trusted_folders.toml.lock"
        )
        lock.chmod(0o444)
        try:
            at_startup = TrustedFoldersManager()
            for_editing = TrustedFoldersManager.read_file()
        finally:
            lock.chmod(0o600)

        assert at_startup.is_trusted(tmp_path) is True
        assert for_editing.is_trusted(tmp_path) is True

    def test_a_lock_on_a_read_only_disk_still_lets_it_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        TrustedFoldersManager().add_trusted(tmp_path)

        def read_only_disk(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.EROFS, "Read-only file system")

        monkeypatch.setattr("vibe.core.trusted_folders._locked", read_only_disk)

        assert TrustedFoldersManager().is_trusted(tmp_path) is True
        assert TrustedFoldersManager.read_file().is_trusted(tmp_path) is True

    def test_a_missing_file_is_not_created_without_the_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        TRUSTED_FOLDERS_FILE.path.unlink(missing_ok=True)

        def read_only_disk(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.EROFS, "Read-only file system")

        monkeypatch.setattr("vibe.core.trusted_folders._locked", read_only_disk)

        assert TrustedFoldersManager().persisted_decisions()["trusted"] == []
        assert not TRUSTED_FOLDERS_FILE.path.exists()

    def test_startup_reads_past_a_lock_held_too_long(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        TrustedFoldersManager().add_trusted(tmp_path)
        monkeypatch.setattr("vibe.core.trusted_folders._LOCK_WAIT_SECONDS", 0.05)
        lock = TRUSTED_FOLDERS_FILE.path.resolve().with_name(
            ".trusted_folders.toml.lock"
        )

        with lock.open("a+b") as handle:
            acquire_file_lock(handle, blocking=True)
            try:
                at_startup = TrustedFoldersManager()
                for_editing = TrustedFoldersManager.read_file()
            finally:
                release_file_lock(handle)

        assert at_startup.is_trusted(tmp_path) is True
        assert for_editing.is_trusted(tmp_path) is True

    def test_startup_with_no_file_waits_for_a_held_lock_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        TRUSTED_FOLDERS_FILE.path.unlink(missing_ok=True)
        monkeypatch.setattr("vibe.core.trusted_folders._LOCK_WAIT_SECONDS", 0.3)
        lock = TRUSTED_FOLDERS_FILE.path.resolve().with_name(
            ".trusted_folders.toml.lock"
        )

        with lock.open("a+b") as handle:
            acquire_file_lock(handle, blocking=True)
            try:
                started = time.monotonic()
                TrustedFoldersManager()
                waited = time.monotonic() - started
            finally:
                release_file_lock(handle)

        assert waited < 0.5, "one wait for the lock, not one to create and one to read"
        assert not TRUSTED_FOLDERS_FILE.path.exists()

    def test_a_lock_held_too_long_is_a_clear_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("vibe.core.trusted_folders._LOCK_WAIT_SECONDS", 0.05)
        lock = TRUSTED_FOLDERS_FILE.path.resolve().with_name(
            ".trusted_folders.toml.lock"
        )
        manager = TrustedFoldersManager.read_file()

        with lock.open("a+b") as handle:
            acquire_file_lock(handle, blocking=True)
            try:
                with pytest.raises(BlockingIOError, match="locked by another Vibe"):
                    manager.trust(tmp_path)
            finally:
                release_file_lock(handle)

    def test_writes_wait_for_the_trust_file_lock(self, tmp_path: Path) -> None:
        lock = TRUSTED_FOLDERS_FILE.path.resolve().with_name(
            ".trusted_folders.toml.lock"
        )
        manager = TrustedFoldersManager.read_file()
        started = threading.Event()

        def edit() -> None:
            started.set()
            manager.trust(tmp_path)

        with lock.open("a+b") as handle:
            acquire_file_lock(handle, blocking=True)
            writer = threading.Thread(target=edit)
            writer.start()
            started.wait()
            writer.join(timeout=0.2)
            assert writer.is_alive(), "the edit must wait for the lock"
            assert not TRUSTED_FOLDERS_FILE.path.exists()
            release_file_lock(handle)
        writer.join(timeout=5)

        assert TrustedFoldersManager().persisted_decisions()["trusted"] == [
            str(tmp_path.resolve())
        ]

    def test_save_replaces_the_file_in_one_step(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)

        assert _leftover_temp_files() == []
        assert TrustedFoldersManager().is_trusted(tmp_path) is True


class TestSessionTrustScopes:
    def test_temporary_grants_and_revocations_stay_in_their_scope(
        self, tmp_path: Path
    ) -> None:
        persisted = TrustedFoldersManager()
        first = persisted.for_session()
        second = persisted.for_session()
        persisted.add_untrusted(tmp_path)

        first.trust_for_session(tmp_path)
        first.trust_for_session(tmp_path)
        assert first.trust_status(tmp_path / "nested") is WorkspaceTrustStatus.SESSION
        assert second.is_trusted(tmp_path) is False
        assert persisted.is_trusted(tmp_path) is False
        assert first.for_session().is_trusted(tmp_path) is False

        second.trust_for_session(tmp_path)
        first.revoke_session_trust(tmp_path)
        assert first.is_trusted(tmp_path) is True
        first.revoke_session_trust(tmp_path)
        assert first.is_trusted(tmp_path) is False
        assert second.is_trusted(tmp_path) is True

    def test_no_decision_trusts_a_scratch_folder(self, tmp_path: Path) -> None:
        persisted = TrustedFoldersManager()
        scratch = SCRATCH_DIR.path / "session-1"
        scratch.mkdir(parents=True)
        persisted.add_trusted(SCRATCH_DIR.path.parent)
        persisted.add_trusted(scratch)
        manager = persisted.for_session()

        manager.trust_for_session(scratch)
        manager.trust_for_session(tmp_path)

        assert manager.is_trusted(scratch / "nested") is False
        assert manager.trust_status(scratch) is WorkspaceTrustStatus.UNTRUSTED
        assert manager.find_trust_root(scratch) is None
        assert manager.is_trusted(tmp_path) is True

    def test_a_repointed_symlink_takes_its_new_targets_decision(
        self, tmp_path: Path
    ) -> None:
        trusted, untrusted = tmp_path / "trusted", tmp_path / "untrusted"
        trusted.mkdir()
        untrusted.mkdir()
        link = tmp_path / "link"
        link.symlink_to(trusted)
        manager = TrustedFoldersManager()
        manager.add_trusted(trusted)
        manager.add_untrusted(untrusted)
        before = manager.is_trusted(link)

        link.unlink()
        link.symlink_to(untrusted)

        assert before is True
        assert manager.is_trusted(link) is False

    def test_persistent_changes_reach_existing_scopes_and_survive_reload(
        self, tmp_path: Path
    ) -> None:
        persisted = TrustedFoldersManager()
        first = persisted.for_session()
        second = persisted.for_session()
        first.add_trusted(tmp_path / "first")
        second.add_trusted(tmp_path / "second")
        first.trust_for_session(tmp_path / "temporary")
        persisted.add_untrusted(tmp_path / "first" / "blocked")

        for scope in (persisted, first, second, TrustedFoldersManager()):
            assert scope.is_trusted(tmp_path / "first") is True
            assert scope.is_trusted(tmp_path / "second") is True
            assert scope.is_trusted(tmp_path / "first" / "blocked") is False
        assert TrustedFoldersManager().is_trusted(tmp_path / "temporary") is None

    def test_child_file_manager_keeps_its_channel_scope(self, tmp_path: Path) -> None:
        from vibe.core.config.harness_files import HarnessFilesManager

        persisted = TrustedFoldersManager()
        parent = HarnessFilesManager(trust_store=persisted.for_session()).for_session(
            tmp_path
        )
        peer = persisted.for_session()
        parent.trust_store.trust_for_session(tmp_path)
        child = parent.for_session(tmp_path / "child")

        assert child.cwd is not None
        assert child.trust_store.is_trusted(child.cwd) is True
        child.trust_store.trust_for_session(tmp_path / "child")
        child.trust_store.revoke_session_trust(tmp_path)
        assert parent.trust_store.is_trusted(tmp_path) is None
        assert child.trust_store.is_trusted(tmp_path / "child") is True
        assert peer.is_trusted(tmp_path / "child") is None


class TestIsTrustedInheritance:
    """Tests for the walk-up trust inheritance behaviour."""

    def test_child_of_trusted_folder_returns_true(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        child = tmp_path / "sub" / "deep"
        child.mkdir(parents=True)
        assert manager.is_trusted(child) is True

    def test_child_of_untrusted_folder_returns_false(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_untrusted(tmp_path)
        child = tmp_path / "sub"
        child.mkdir()
        assert manager.is_trusted(child) is False

    def test_most_specific_ancestor_wins(self, tmp_path: Path) -> None:
        parent = tmp_path / "parent"
        child = parent / "child"
        child.mkdir(parents=True)

        manager = TrustedFoldersManager()
        manager.add_trusted(parent)
        manager.add_untrusted(child)

        assert manager.is_trusted(parent) is True
        assert manager.is_trusted(child) is False
        assert manager.is_trusted(child / "grandchild") is False

    def test_untrusted_parent_trusted_child(self, tmp_path: Path) -> None:
        parent = tmp_path / "parent"
        child = parent / "child"
        child.mkdir(parents=True)

        manager = TrustedFoldersManager()
        manager.add_untrusted(parent)
        manager.add_trusted(child)

        assert manager.is_trusted(parent) is False
        assert manager.is_trusted(child) is True
        assert manager.is_trusted(child / "grandchild") is True

    def test_deep_nesting_inherits_trust(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        deep = tmp_path / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        assert manager.is_trusted(deep) is True

    def test_no_match_returns_none(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        assert manager.is_trusted(tmp_path / "unknown") is None


class TestFindTrustRoot:
    def test_returns_path_when_path_is_trusted(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        assert manager.find_trust_root(tmp_path) == tmp_path.resolve()

    def test_returns_ancestor_when_child(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        child = tmp_path / "sub" / "deep"
        child.mkdir(parents=True)
        assert manager.find_trust_root(child) == tmp_path.resolve()

    def test_returns_none_when_no_trusted_ancestor(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        assert manager.find_trust_root(tmp_path) is None

    def test_returns_closest_trusted_ancestor(self, tmp_path: Path) -> None:
        parent = tmp_path / "parent"
        child = parent / "child"
        child.mkdir(parents=True)
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        manager.add_trusted(parent)
        # child should find parent (closest), not tmp_path
        assert manager.find_trust_root(child) == parent.resolve()

    def test_returns_none_when_closer_ancestor_is_untrusted(
        self, tmp_path: Path
    ) -> None:
        parent = tmp_path / "parent"
        child = parent / "child"
        child.mkdir(parents=True)
        manager = TrustedFoldersManager()
        manager.add_untrusted(parent)
        manager.add_trusted(tmp_path)
        # The closer untrusted ancestor blocks the higher trusted one.
        assert manager.find_trust_root(child) is None

    def test_returns_none_when_path_itself_is_untrusted(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_untrusted(tmp_path)
        assert manager.find_trust_root(tmp_path) is None


class TestIsExplicitlyUntrusted:
    def test_returns_true_for_path_in_untrusted_list(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_untrusted(tmp_path)
        assert manager.is_explicitly_untrusted(tmp_path) is True

    def test_returns_false_for_unknown_path(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        assert manager.is_explicitly_untrusted(tmp_path) is False

    def test_does_not_walk_ancestors(self, tmp_path: Path) -> None:
        child = tmp_path / "child"
        child.mkdir()
        manager = TrustedFoldersManager()
        manager.add_untrusted(tmp_path)
        # parent is untrusted, but child itself is not in the list
        assert manager.is_explicitly_untrusted(child) is False

    def test_returns_false_for_trusted_path(self, tmp_path: Path) -> None:
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        assert manager.is_explicitly_untrusted(tmp_path) is False


class TestHasAgentsMdFile:
    def test_returns_false_for_empty_directory(self, tmp_path: Path) -> None:
        assert has_agents_md_file(tmp_path) is False

    def test_returns_true_when_agents_md_exists(self, tmp_path: Path) -> None:
        (tmp_path / "AGENTS.md").write_text("# Agents", encoding="utf-8")
        assert has_agents_md_file(tmp_path) is True

    def test_returns_false_when_only_other_files_exist(self, tmp_path: Path) -> None:
        (tmp_path / "README.md").write_text("", encoding="utf-8")
        (tmp_path / ".vibe").mkdir()
        assert has_agents_md_file(tmp_path) is False

    def test_agents_md_filename_constant(self) -> None:
        assert AGENTS_MD_FILENAME == "AGENTS.md"

    def test_unreadable_agents_md_does_not_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        denied = (tmp_path / "AGENTS.md").resolve()

        def fake_is_file(self: Path) -> bool:
            if self.resolve() == denied:
                raise PermissionError(13, "Permission denied")
            return False

        monkeypatch.setattr(Path, "is_file", fake_is_file)
        assert has_agents_md_file(tmp_path) is False


class TestFindTrustableFiles:
    def test_returns_empty_for_clean_directory(self, tmp_path: Path) -> None:
        (tmp_path / "src").mkdir()
        assert find_trustable_files(tmp_path) == []

    def test_detects_vibe_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".vibe" / "tools").mkdir(parents=True)
        result = find_trustable_files(tmp_path)
        assert ".vibe/" in result

    def test_detects_agents_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".agents" / "skills").mkdir(parents=True)
        result = find_trustable_files(tmp_path)
        assert ".agents/" in result

    def test_ignores_empty_vibe_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".vibe").mkdir()
        assert find_trustable_files(tmp_path) == []

    def test_ignores_empty_agents_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".agents").mkdir()
        assert find_trustable_files(tmp_path) == []

    def test_detects_agents_md(self, tmp_path: Path) -> None:
        (tmp_path / "AGENTS.md").write_text("# Agent", encoding="utf-8")
        result = find_trustable_files(tmp_path)
        assert "AGENTS.md" in result

    def test_returns_empty_when_no_trustable_content(self, tmp_path: Path) -> None:
        (tmp_path / "other.txt").write_text("", encoding="utf-8")
        assert find_trustable_files(tmp_path) == []

    def test_ignores_vibe_config_in_subfolder(self, tmp_path: Path) -> None:
        (tmp_path / "sub" / ".vibe" / "skills").mkdir(parents=True)
        assert find_trustable_files(tmp_path) == []

    def test_ignores_agents_skills_in_subfolder(self, tmp_path: Path) -> None:
        (tmp_path / "deep" / "nested" / ".agents" / "skills").mkdir(parents=True)
        assert find_trustable_files(tmp_path) == []

    def test_returns_empty_when_config_only_in_subfolder(self, tmp_path: Path) -> None:
        (tmp_path / "node_modules" / ".vibe" / "skills").mkdir(parents=True)
        assert find_trustable_files(tmp_path) == []

    def test_detects_multiple_files_at_root(self, tmp_path: Path) -> None:
        (tmp_path / ".vibe" / "skills").mkdir(parents=True)
        (tmp_path / ".agents" / "skills").mkdir(parents=True)
        (tmp_path / "AGENTS.md").write_text("# Agent", encoding="utf-8")
        result = find_trustable_files(tmp_path)
        assert ".vibe/" in result
        assert ".agents/" in result
        assert "AGENTS.md" in result

    def test_no_duplicates_for_root_vibe_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".vibe" / "tools").mkdir(parents=True)
        result = find_trustable_files(tmp_path)
        assert result.count(".vibe/") == 1


class TestFindUntrustedConfigDirs:
    def test_detects_untrusted_vibe_under_trusted_cwd(self, tmp_path: Path) -> None:
        vibe_dir = tmp_path / ".vibe"
        (vibe_dir / "tools").mkdir(parents=True)
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        manager.add_untrusted(vibe_dir)

        assert find_untrusted_config_dirs(tmp_path, manager=manager) == [
            vibe_dir.resolve()
        ]

    def test_returns_empty_when_cwd_not_trusted(self, tmp_path: Path) -> None:
        vibe_dir = tmp_path / ".vibe"
        (vibe_dir / "tools").mkdir(parents=True)
        manager = TrustedFoldersManager()
        manager.add_untrusted(vibe_dir)

        # cwd itself is undecided, so there is nothing to recover.
        assert find_untrusted_config_dirs(tmp_path, manager=manager) == []

    def test_returns_empty_when_cwd_explicitly_untrusted(self, tmp_path: Path) -> None:
        vibe_dir = tmp_path / ".vibe"
        (vibe_dir / "tools").mkdir(parents=True)
        manager = TrustedFoldersManager()
        manager.add_untrusted(tmp_path)
        manager.add_untrusted(vibe_dir)

        assert find_untrusted_config_dirs(tmp_path, manager=manager) == []

    def test_ignores_config_dir_that_is_not_explicitly_untrusted(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".vibe" / "tools").mkdir(parents=True)
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)

        assert find_untrusted_config_dirs(tmp_path, manager=manager) == []

    def test_ignores_empty_config_dir(self, tmp_path: Path) -> None:
        vibe_dir = tmp_path / ".vibe"
        vibe_dir.mkdir()
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        manager.add_untrusted(vibe_dir)

        # No content means find_local_config_dirs ignores it.
        assert find_untrusted_config_dirs(tmp_path, manager=manager) == []

    def test_detects_multiple_untrusted_config_dirs_sorted(
        self, tmp_path: Path
    ) -> None:
        vibe_dir = tmp_path / ".vibe"
        agents_dir = tmp_path / ".agents"
        (vibe_dir / "tools").mkdir(parents=True)
        (agents_dir / "skills").mkdir(parents=True)
        manager = TrustedFoldersManager()
        manager.add_trusted(tmp_path)
        manager.add_untrusted(vibe_dir)
        manager.add_untrusted(agents_dir)

        assert find_untrusted_config_dirs(tmp_path, manager=manager) == [
            agents_dir.resolve(),
            vibe_dir.resolve(),
        ]


def _make_git_repo(path: Path) -> None:
    git_dir = path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


class TestFindRepoTrustableFilesForCwd:
    def test_returns_empty_when_repo_root_is_none(self, tmp_path: Path) -> None:
        assert find_repo_trustable_files_for_cwd(tmp_path, None) == []

    def test_returns_empty_when_repo_root_is_not_ancestor(self, tmp_path: Path) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        repo = tmp_path / "repo"
        repo.mkdir()
        _make_git_repo(repo)
        assert find_repo_trustable_files_for_cwd(cwd, repo) == []

    def test_includes_root_trustable_files(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _make_git_repo(repo)
        (repo / ".vibe" / "skills").mkdir(parents=True)
        (repo / ".agents" / "skills").mkdir(parents=True)
        (repo / "AGENTS.md").write_text("# Agent", encoding="utf-8")
        cwd = repo / "src" / "pkg"
        cwd.mkdir(parents=True)

        assert find_repo_trustable_files_for_cwd(cwd, repo) == [
            ".agents/",
            ".vibe/",
            "AGENTS.md",
        ]

    def test_includes_agents_md_between_cwd_and_repo_root(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _make_git_repo(repo)
        cwd = repo / "src" / "pkg" / "deep"
        cwd.mkdir(parents=True)
        (repo / "src" / "AGENTS.md").write_text("# Source", encoding="utf-8")
        (repo / "src" / "pkg" / "AGENTS.md").write_text("# Package", encoding="utf-8")
        (cwd / "AGENTS.md").write_text("# Cwd", encoding="utf-8")

        assert find_repo_trustable_files_for_cwd(cwd, repo) == [
            "src/AGENTS.md",
            "src/pkg/AGENTS.md",
        ]


class TestFindGitRepoAncestor:
    def test_returns_path_when_directly_contains_git(self, tmp_path: Path) -> None:
        _make_git_repo(tmp_path)
        assert find_git_repo_ancestor(tmp_path) == tmp_path.resolve()

    def test_ignores_git_file_pointer(self, tmp_path: Path) -> None:
        (tmp_path / ".git").write_text("gitdir: /elsewhere", encoding="utf-8")
        # Not a directory, so not treated as a repo root.
        assert find_git_repo_ancestor(tmp_path) is None

    def test_ignores_empty_git_directory(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir()
        # Missing HEAD, so not a real repo.
        assert find_git_repo_ancestor(tmp_path) is None

    def test_returns_closest_ancestor_with_git(self, tmp_path: Path) -> None:
        _make_git_repo(tmp_path)
        nested = tmp_path / "a" / "b" / "c"
        nested.mkdir(parents=True)
        assert find_git_repo_ancestor(nested) == tmp_path.resolve()

    def test_returns_innermost_when_multiple_git_repos(self, tmp_path: Path) -> None:
        _make_git_repo(tmp_path)
        inner = tmp_path / "sub"
        inner.mkdir()
        _make_git_repo(inner)
        child = inner / "deep"
        child.mkdir()
        assert find_git_repo_ancestor(child) == inner.resolve()

    def test_returns_none_when_no_git_anywhere(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path.parent))
        assert find_git_repo_ancestor(tmp_path / "a") is None

    def test_excludes_home_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        _make_git_repo(home)
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
        sub = home / "project"
        sub.mkdir()
        assert find_git_repo_ancestor(sub) is None

    def test_terminates_at_filesystem_root_without_git(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "nope"))
        assert find_git_repo_ancestor(tmp_path) is None

    def test_unreadable_ancestor_git_head_does_not_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ancestor = tmp_path / "mnt" / "vast"
        (ancestor / ".git").mkdir(parents=True)
        cwd = ancestor / "project"
        cwd.mkdir()

        real_is_file = Path.is_file
        denied = (ancestor / ".git" / "HEAD").resolve()

        def fake_is_file(self: Path) -> bool:
            if self.resolve() == denied:
                raise PermissionError(13, "Permission denied")
            return real_is_file(self)

        monkeypatch.setattr(Path, "is_file", fake_is_file)
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "home"))

        assert find_git_repo_ancestor(cwd) is None
