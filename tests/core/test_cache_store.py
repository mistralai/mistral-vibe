from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tomllib

import pytest

from vibe.utils.cache_store import FileSystemCacheStore


class TestFileSystemCacheStore:
    def test_reads_valid_toml_section(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "cache.toml"
        cache_path.write_text('[update_cache]\nlatest_version = "1.0.0"\n')
        store = FileSystemCacheStore(cache_path)

        result = store.read_section("update_cache")

        assert result["latest_version"] == "1.0.0"

    def test_returns_empty_dict_when_file_is_missing(self, tmp_path: Path) -> None:
        store = FileSystemCacheStore(tmp_path / "missing.toml")

        assert store.read_section("update_cache") == {}

    def test_returns_empty_dict_when_file_is_corrupted(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "cache.toml"
        cache_path.write_text("{bad toml")
        store = FileSystemCacheStore(cache_path)

        assert store.read_section("update_cache") == {}

    @pytest.mark.parametrize("corrupt", [b"{bad toml", b"\xff"])
    def test_rebuilds_corrupted_cache_without_losing_the_original(
        self, tmp_path: Path, corrupt: bytes
    ) -> None:
        cache_path = tmp_path / "cache.toml"
        cache_path.write_bytes(corrupt)
        store = FileSystemCacheStore(cache_path)
        assert store.read_section("feedback") == {}

        store.write_section("feedback", {"last_shown_at": 100})

        assert store.read_section("feedback") == {"last_shown_at": 100}
        assert [
            backup.read_bytes() for backup in tmp_path.glob("cache.corrupt-*.toml")
        ] == [corrupt]

    def test_writes_new_file(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "cache.toml"
        store = FileSystemCacheStore(cache_path)

        store.write_section("feedback", {"last_shown_at": 100.0})

        with cache_path.open("rb") as f:
            data = tomllib.load(f)
        assert data["feedback"]["last_shown_at"] == 100.0

    def test_merges_with_existing(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "cache.toml"
        cache_path.write_text('[update_cache]\nlatest_version = "1.0.0"\n')
        store = FileSystemCacheStore(cache_path)

        store.write_section("feedback", {"last_shown_at": 200.0})

        with cache_path.open("rb") as f:
            data = tomllib.load(f)
        assert data["update_cache"]["latest_version"] == "1.0.0"
        assert data["feedback"]["last_shown_at"] == 200.0

    def test_merges_within_section_and_leaves_other_sections_alone(
        self, tmp_path: Path
    ) -> None:
        cache_path = tmp_path / "cache.toml"
        cache_path.write_text(
            "[update_cache]\n"
            'latest_version = "1.0.0"\n'
            "stored_at_timestamp = 1\n"
            'seen_whats_new_version = "1.0.0"\n\n'
            "[feedback]\n"
            "last_shown_at = 100.0\n"
        )
        store = FileSystemCacheStore(cache_path)

        store.write_section(
            "update_cache", {"latest_version": "2.0.0", "stored_at_timestamp": 2}
        )

        with cache_path.open("rb") as f:
            data = tomllib.load(f)
        assert data["update_cache"]["latest_version"] == "2.0.0"
        assert data["update_cache"]["stored_at_timestamp"] == 2
        assert data["update_cache"]["seen_whats_new_version"] == "1.0.0"
        assert data["feedback"]["last_shown_at"] == 100.0

    def test_reads_section(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "cache.toml"
        cache_path.write_text("[feedback]\nlast_shown_at = 100\n")
        store = FileSystemCacheStore(cache_path)

        assert store.read_section("feedback") == {"last_shown_at": 100}

    def test_returns_empty_dict_for_missing_section(self, tmp_path: Path) -> None:
        store = FileSystemCacheStore(tmp_path / "cache.toml")

        assert store.read_section("feedback") == {}

    def test_writes_section(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "cache.toml"
        store = FileSystemCacheStore(cache_path)

        store.write_section("feedback", {"last_shown_at": 100})

        with cache_path.open("rb") as f:
            data = tomllib.load(f)
        assert data["feedback"]["last_shown_at"] == 100

    def test_replaces_non_table_section_when_writing(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "cache.toml"
        cache_path.write_text('feedback = "not-a-table"\n')
        store = FileSystemCacheStore(cache_path)

        store.write_section("feedback", {"last_shown_at": 100})

        with cache_path.open("rb") as f:
            data = tomllib.load(f)
        assert data["feedback"]["last_shown_at"] == 100

    def test_concurrent_writes_to_distinct_sections_do_not_clobber(
        self, tmp_path: Path
    ) -> None:
        # Startup writers race on one file; without serialized read-modify-write
        # the last writer wins and drops the others' sections.
        cache_path = tmp_path / "cache.toml"
        sections = [f"section_{i}" for i in range(40)]

        def write(section: str) -> None:
            FileSystemCacheStore(cache_path).write_section(section, {"value": section})

        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(write, sections))

        with cache_path.open("rb") as f:
            data = tomllib.load(f)
        assert {s: {"value": s} for s in sections} == data
