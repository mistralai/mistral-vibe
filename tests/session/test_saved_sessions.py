from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from vibe.core.config import SessionLoggingConfig
from vibe.core.session.saved_sessions import (
    delete_saved_session,
    relocate_saved_session,
    update_saved_session_archive,
    update_saved_session_title,
)
from vibe.core.session.session_index import SessionIndex


@pytest.fixture
def temp_session_dir(tmp_path: Path) -> Path:
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    return session_dir


@pytest.fixture
def session_config(temp_session_dir: Path) -> SessionLoggingConfig:
    return SessionLoggingConfig(
        save_dir=str(temp_session_dir), session_prefix="test", enabled=True
    )


def write_saved_session(
    session_config: SessionLoggingConfig,
    timestamp: str,
    short_id: str,
    metadata: dict[str, object],
) -> Path:
    saved_session_dir = Path(session_config.save_dir) / f"test_{timestamp}_{short_id}"
    saved_session_dir.mkdir()
    (saved_session_dir / "messages.jsonl").write_text(
        '{"role": "user", "content": "Hello"}\n', encoding="utf-8"
    )
    (saved_session_dir / "meta.json").write_text(json.dumps(metadata), encoding="utf-8")
    return saved_session_dir


class TestRelocateSavedSession:
    @pytest.mark.asyncio
    async def test_names_the_new_directory_and_remembers_the_old_one(
        self, session_config: SessionLoggingConfig
    ) -> None:
        # The two fields answer different questions. `working_directory` is
        # where the session is working, which is what the interface shows;
        # `origin_directory` is where it began, which is what keeps it findable
        # from there. A move that overwrote one without promoting the other
        # would drop the session out of the listing it was started from.
        write_saved_session(
            session_config,
            "20240101_120000",
            "aaaaaaaa",
            {
                "session_id": "aaaaaaaa-1111",
                "environment": {"working_directory": "/repo", "shell": "zsh"},
                "title": "Moving session",
            },
        )

        updated = await relocate_saved_session(
            "aaaaaaaa-1111", Path("/repo/worktrees/feature"), session_config
        )

        assert updated["environment"]["working_directory"] == "/repo/worktrees/feature"
        assert updated["origin_directory"] == "/repo"
        # Untouched neighbours in the same block, and the rest of the record.
        assert updated["environment"]["shell"] == "zsh"
        assert updated["title"] == "Moving session"

    @pytest.mark.asyncio
    async def test_a_second_move_keeps_the_first_origin(
        self, session_config: SessionLoggingConfig
    ) -> None:
        # Promotion happens once. Re-promoting on every move would walk the
        # origin forward until it named the previous directory rather than the
        # first, which is the one the listing matches on.
        write_saved_session(
            session_config,
            "20240101_120000",
            "bbbbbbbb",
            {
                "session_id": "bbbbbbbb-2222",
                "environment": {"working_directory": "/repo"},
            },
        )

        await relocate_saved_session(
            "bbbbbbbb-2222", Path("/repo/worktrees/one"), session_config
        )
        updated = await relocate_saved_session(
            "bbbbbbbb-2222", Path("/repo/worktrees/two"), session_config
        )

        assert updated["environment"]["working_directory"] == "/repo/worktrees/two"
        assert updated["origin_directory"] == "/repo"

    @pytest.mark.asyncio
    async def test_the_move_reaches_disk(
        self, session_config: SessionLoggingConfig
    ) -> None:
        saved_session_dir = write_saved_session(
            session_config,
            "20240101_120000",
            "cccccccc",
            {
                "session_id": "cccccccc-3333",
                "environment": {"working_directory": "/repo"},
            },
        )

        await relocate_saved_session(
            "cccccccc-3333", Path("/repo/worktrees/feature"), session_config
        )

        persisted = json.loads(
            (saved_session_dir / "meta.json").read_text(encoding="utf-8")
        )
        assert (
            persisted["environment"]["working_directory"] == "/repo/worktrees/feature"
        )
        assert persisted["origin_directory"] == "/repo"

    @pytest.mark.asyncio
    async def test_the_recorded_repository_and_checkout_are_dropped_with_the_old_folder(
        self, session_config: SessionLoggingConfig
    ) -> None:
        write_saved_session(
            session_config,
            "20240101_120000",
            "dddddddd",
            {
                "session_id": "dddddddd-4444",
                "environment": {"working_directory": "/repo"},
                "repository_root": "/repo",
                "checkout_root": "/repo",
            },
        )

        updated = await relocate_saved_session(
            "dddddddd-4444", Path("/elsewhere"), session_config
        )

        assert "repository_root" not in updated
        assert "checkout_root" not in updated


class TestUpdateSavedSessionTitle:
    @pytest.mark.asyncio
    async def test_updates_saved_session_title_without_losing_existing_metadata(
        self, session_config: SessionLoggingConfig
    ) -> None:
        session_dir = Path(session_config.save_dir)
        saved_session_dir = session_dir / "test_20240101_120000_aaaaaaaa"
        saved_session_dir.mkdir()

        (saved_session_dir / "messages.jsonl").write_text(
            '{"role": "user", "content": "Hello"}\n', encoding="utf-8"
        )

        original_metadata = {
            "session_id": "aaaaaaaa-1111",
            "start_time": "2024-01-01T12:00:00Z",
            "end_time": "2024-01-01T12:05:00Z",
            "git_commit": None,
            "git_branch": None,
            "username": "test-user",
            "environment": {"working_directory": "/home/user/project"},
            "title": "Old title",
            "stats": {"steps": 2},
            "total_messages": 1,
            "tools_available": [
                {
                    "type": "function",
                    "function": {"name": "bash", "description": "Run shell commands"},
                }
            ],
            "config": {"active_model": "test-model"},
            "system_prompt": {"role": "system", "content": "You are helpful"},
        }
        metadata_file = saved_session_dir / "meta.json"
        metadata_file.write_text(json.dumps(original_metadata), encoding="utf-8")

        updated_metadata = await update_saved_session_title(
            "aaaaaaaa-1111", "Renamed session", session_config
        )

        assert updated_metadata == {
            **original_metadata,
            "title": "Renamed session",
            "title_source": "manual",
        }
        assert json.loads(metadata_file.read_text(encoding="utf-8")) == updated_metadata

    @pytest.mark.asyncio
    async def test_rejects_empty_title(
        self, session_config: SessionLoggingConfig
    ) -> None:
        session_dir = Path(session_config.save_dir)
        saved_session_dir = session_dir / "test_20240101_120000_bbbbbbbb"
        saved_session_dir.mkdir()

        (saved_session_dir / "messages.jsonl").write_text(
            '{"role": "user", "content": "Hello"}\n', encoding="utf-8"
        )

        original_metadata = {
            "session_id": "bbbbbbbb-2222",
            "start_time": "2024-01-01T12:00:00Z",
            "end_time": "2024-01-01T12:05:00Z",
            "git_commit": None,
            "git_branch": None,
            "username": "test-user",
            "environment": {"working_directory": "/home/user/project"},
            "title": "Manual title",
            "title_source": "manual",
            "stats": {"steps": 2},
        }
        metadata_file = saved_session_dir / "meta.json"
        metadata_file.write_text(json.dumps(original_metadata), encoding="utf-8")

        with pytest.raises(ValueError, match="Session title cannot be empty."):
            await update_saved_session_title("bbbbbbbb-2222", "   ", session_config)

    @pytest.mark.asyncio
    async def test_preserves_saved_session_end_time_when_updating_title(
        self, session_config: SessionLoggingConfig
    ) -> None:
        session_dir = Path(session_config.save_dir)
        saved_session_dir = session_dir / "test_20240101_120000_cccccccc"
        saved_session_dir.mkdir()

        (saved_session_dir / "messages.jsonl").write_text(
            '{"role": "user", "content": "Hello"}\n', encoding="utf-8"
        )

        original_metadata = {
            "session_id": "cccccccc-3333",
            "start_time": "2024-01-01T12:00:00Z",
            "end_time": "2024-01-01T12:05:00Z",
            "git_commit": None,
            "git_branch": None,
            "username": "test-user",
            "environment": {"working_directory": "/home/user/project"},
            "title": "Old title",
        }
        metadata_file = saved_session_dir / "meta.json"
        metadata_file.write_text(json.dumps(original_metadata), encoding="utf-8")

        updated_metadata = await update_saved_session_title(
            "cccccccc-3333", "Renamed session", session_config
        )

        assert updated_metadata == {
            **original_metadata,
            "title": "Renamed session",
            "title_source": "manual",
        }
        assert json.loads(metadata_file.read_text(encoding="utf-8")) == updated_metadata

    @pytest.mark.asyncio
    async def test_raises_for_missing_saved_session(
        self, session_config: SessionLoggingConfig
    ) -> None:
        with pytest.raises(ValueError, match="Session not found: missing-session"):
            await update_saved_session_title(
                "missing-session", "Renamed", session_config
            )

    @pytest.mark.asyncio
    async def test_skips_non_object_candidate_metadata(
        self, session_config: SessionLoggingConfig
    ) -> None:
        session_dir = Path(session_config.save_dir)
        saved_session_dir = session_dir / "test_20240101_120000_eeeeeeee"
        saved_session_dir.mkdir()

        (saved_session_dir / "messages.jsonl").write_text(
            '{"role": "user", "content": "Hello"}\n', encoding="utf-8"
        )
        (saved_session_dir / "meta.json").write_text("[]", encoding="utf-8")

        with pytest.raises(ValueError, match="Session not found: eeeeeeee-5555"):
            await update_saved_session_title("eeeeeeee-5555", "Renamed", session_config)

    @pytest.mark.asyncio
    async def test_requires_exact_saved_session_id(
        self, session_config: SessionLoggingConfig
    ) -> None:
        session_dir = Path(session_config.save_dir)
        saved_session_dir = session_dir / "test_20240101_120000_dddddddd"
        saved_session_dir.mkdir()

        (saved_session_dir / "messages.jsonl").write_text(
            '{"role": "user", "content": "Hello"}\n', encoding="utf-8"
        )

        original_metadata = {
            "session_id": "dddddddd-4444",
            "start_time": "2024-01-01T12:00:00Z",
            "end_time": "2024-01-01T12:05:00Z",
            "git_commit": None,
            "git_branch": None,
            "username": "test-user",
            "environment": {"working_directory": "/home/user/project"},
            "title": "Old title",
        }
        metadata_file = saved_session_dir / "meta.json"
        metadata_file.write_text(json.dumps(original_metadata), encoding="utf-8")

        with pytest.raises(ValueError, match="Session not found: dddddddd"):
            await update_saved_session_title("dddddddd", "Renamed", session_config)

        assert (
            json.loads(metadata_file.read_text(encoding="utf-8")) == original_metadata
        )


def _read_meta(session_dir: Path) -> dict[str, object]:
    return json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))


class TestUpdateSavedSessionArchive:
    _PIN = "2024-01-01T12:00:00+00:00"
    _ARC = "2024-02-01T08:30:00+00:00"
    _LATER = "2024-03-01T00:00:00+00:00"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("init", "val", "exp"),
        [
            ({"pinned_at": _PIN}, _ARC, _ARC),
            ({"archived_at": _ARC, "pinned_at": _PIN}, _LATER, _ARC),
            ({"archived_at": _ARC}, None, None),
            ({"archived_at": ""}, _ARC, _ARC),
            ({"archived_at": 123}, _ARC, _ARC),
        ],
    )
    async def test_archive_state_transitions(
        self,
        session_config: SessionLoggingConfig,
        init: dict[str, object],
        val: str | None,
        exp: str | None,
    ) -> None:
        c, sid = session_config, "aaaaaaaa-1111"
        base: dict[str, object] = {"session_id": sid, "title": "Saved"}
        saved = write_saved_session(c, "20240101_120000", "aaaaaaaa", {**base, **init})
        updated = await update_saved_session_archive(sid, val, c)
        pin = {"pinned_at": None} if val is not None else {}
        expected = {**base, "archived_at": exp, **pin}
        assert updated == expected and _read_meta(saved) == expected

    @pytest.mark.asyncio
    async def test_exact_session_id_and_short_id_collision(
        self, session_config: SessionLoggingConfig
    ) -> None:
        c, s1, s2 = session_config, "eeeeeeee-1111", "eeeeeeee-2222"
        a = write_saved_session(c, "20240101_120000", "eeeeeeee", {"session_id": s1})
        b = write_saved_session(c, "20240101_120500", "eeeeeeee", {"session_id": s2})
        await update_saved_session_archive(s2, self._ARC, c)
        assert "archived_at" not in _read_meta(a)
        assert _read_meta(b)["archived_at"] == self._ARC
        for bad in ("eeeeeeee", "missing-session"):
            with pytest.raises(ValueError, match=f"Session not found: {bad}"):
                await update_saved_session_archive(bad, self._ARC, c)

    @pytest.mark.asyncio
    async def test_rapid_metadata_update_advances_mtime_for_session_index(
        self, session_config: SessionLoggingConfig
    ) -> None:
        c, sid = session_config, "abababab-1111"
        d = write_saved_session(c, "20240101_120000", "abababab", {"session_id": sid})
        meta = d / "meta.json"
        future = meta.stat().st_mtime_ns + 60_000_000_000
        os.utime(meta, ns=(future, future))
        index = SessionIndex(Path(c.save_dir), c.session_prefix)
        assert index.list()[0]["title"] is None
        await update_saved_session_title(sid, "New", c)
        after_rename = meta.stat().st_mtime_ns
        assert after_rename > future and index.list()[0]["title"] == "New"
        await update_saved_session_archive(sid, self._ARC, c)
        assert meta.stat().st_mtime_ns > after_rename
        assert index.list()[0]["archived_at"] == self._ARC

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("granularity_ns", "expected_steps"),
        [
            (1_000_000, [1_000, 1_000_000]),
            (1_000_000_000, [1_000, 1_000_000, 1_000_000_000]),
            (2_000_000_000, [1_000, 1_000_000, 1_000_000_000, 2_000_000_000]),
        ],
    )
    async def test_persist_metadata_steps_mtime_on_coarse_filesystem(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        granularity_ns: int,
        expected_steps: list[int],
    ) -> None:
        from vibe.core.session import metadata as metadata_module

        meta = tmp_path / "meta.json"
        meta.write_text('{"title": "Original"}', encoding="utf-8")
        base_ns = (
            (meta.stat().st_mtime_ns + 60_000_000_000) // granularity_ns
        ) * granularity_ns
        os.utime(meta, ns=(base_ns, base_ns))

        real_utime = os.utime
        steps: list[int] = []

        def coarse_utime(
            path: os.PathLike[str] | str,
            times: tuple[int | float, int | float] | None = None,
            *,
            ns: tuple[int, int] | None = None,
        ) -> None:
            if ns is None:
                real_utime(path, times)
                return
            steps.append(ns[1] - base_ns)
            real_utime(path, ns=(ns[0], (ns[1] // granularity_ns) * granularity_ns))

        monkeypatch.setattr(metadata_module.os, "utime", coarse_utime)
        await metadata_module.persist_metadata({"title": "Updated"}, tmp_path)
        assert steps == expected_steps
        assert meta.stat().st_mtime_ns == base_ns + granularity_ns


class TestDeleteSavedSession:
    @pytest.mark.asyncio
    async def test_deletes_saved_session_directory(
        self, session_config: SessionLoggingConfig
    ) -> None:
        target_dir = write_saved_session(
            session_config,
            "20240101_120000",
            "ffffffff",
            {"session_id": "ffffffff-6666", "title": "Target"},
        )
        other_dir = write_saved_session(
            session_config,
            "20240101_120000",
            "11111111",
            {"session_id": "11111111-7777", "title": "Other"},
        )

        await delete_saved_session("ffffffff-6666", session_config)

        assert not target_dir.exists()
        assert other_dir.exists()

    @pytest.mark.asyncio
    async def test_succeeds_for_missing_saved_session(
        self, session_config: SessionLoggingConfig
    ) -> None:
        await delete_saved_session("missing-session", session_config)

    @pytest.mark.asyncio
    async def test_requires_exact_saved_session_id_before_deleting(
        self, session_config: SessionLoggingConfig
    ) -> None:
        collision_dir = write_saved_session(
            session_config,
            "20240101_120000",
            "aaaaaaaa",
            {"session_id": "aaaaaaaa-1111", "title": "Collision"},
        )
        target_dir = write_saved_session(
            session_config,
            "20240101_120500",
            "aaaaaaaa",
            {"session_id": "aaaaaaaa-2222", "title": "Target"},
        )

        await delete_saved_session("aaaaaaaa-2222", session_config)

        assert collision_dir.exists()
        assert not target_dir.exists()

    @pytest.mark.asyncio
    async def test_skips_invalid_candidate_metadata_before_deleting(
        self, session_config: SessionLoggingConfig
    ) -> None:
        invalid_dir = Path(session_config.save_dir) / "test_20240101_120000_bbbbbbbb"
        invalid_dir.mkdir()
        (invalid_dir / "messages.jsonl").write_text(
            '{"role": "user", "content": "Hello"}\n', encoding="utf-8"
        )
        (invalid_dir / "meta.json").write_text("[]", encoding="utf-8")
        target_dir = write_saved_session(
            session_config,
            "20240101_120500",
            "bbbbbbbb",
            {"session_id": "bbbbbbbb-3333", "title": "Target"},
        )

        await delete_saved_session("bbbbbbbb-3333", session_config)

        assert invalid_dir.exists()
        assert not target_dir.exists()
