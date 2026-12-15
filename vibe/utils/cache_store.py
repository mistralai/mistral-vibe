from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import secrets
import tomllib
from typing import Any, Protocol

from vibe.observability.logging import logger
from vibe.utils.file_lock import exclusive_file_lock
from vibe.utils.io import atomic_write_bytes
from vibe.utils.toml_writer import dump_toml
from vibe.utils.vibe_home import get_vibe_home

__all__ = [
    "CacheStore",
    "FileSystemCacheStore",
    "InMemoryCacheStore",
    "read_cache_file",
]


class CacheStore(Protocol):
    def read_section(self, section: str) -> dict[str, Any]: ...

    def write_section(self, section: str, data: dict[str, Any]) -> None: ...


class InMemoryCacheStore:
    def __init__(self) -> None:
        self._sections: dict[str, dict[str, Any]] = {}

    def read_section(self, section: str) -> dict[str, Any]:
        return dict(self._sections.get(section, {}))

    def write_section(self, section: str, data: dict[str, Any]) -> None:
        self._sections.setdefault(section, {}).update(data)


class FileSystemCacheStore:
    def __init__(self, cache_path: Path | str | None = None) -> None:
        self._cache_path = (
            Path(cache_path)
            if cache_path is not None
            else get_vibe_home() / "cache.toml"
        )

    def read_section(self, section: str) -> dict[str, Any]:
        try:
            data = read_cache_file(self._cache_path).get(section)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return dict(data)

    def write_section(self, section: str, data: dict[str, Any]) -> None:
        try:
            with exclusive_file_lock(self._cache_path):
                try:
                    existing = _read_cache(self._cache_path)
                except (UnicodeDecodeError, tomllib.TOMLDecodeError):
                    backup = self._cache_path.with_name(
                        f"{self._cache_path.stem}.corrupt-{secrets.token_hex(8)}"
                        f"{self._cache_path.suffix}"
                    )
                    atomic_write_bytes(
                        backup, self._cache_path.read_bytes(), mode=0o600
                    )
                    existing = {}
                section_data = existing.get(section)
                if not isinstance(section_data, dict):
                    section_data = {}
                    existing[section] = section_data
                section_data.update(data)
                encoded = BytesIO()
                dump_toml(existing, encoded)
                atomic_write_bytes(self._cache_path, encoded.getvalue())
        except (OSError, tomllib.TOMLDecodeError):
            logger.debug(
                "Failed to update cache file %s", self._cache_path, exc_info=True
            )


def read_cache_file(path: Path) -> dict[str, Any]:
    # Windows Python readers do not share delete access with atomic replacement.
    if os.name != "nt":
        return _read_cache(path)
    with exclusive_file_lock(path):
        return _read_cache(path)


def _read_cache(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
